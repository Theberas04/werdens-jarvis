"""De telefoonlijn: AudioSocket (praten) en AMI (zelf bellen).

Asterisk praat met ons via het AudioSocket-protocol: een TCP-verbinding per
gesprek, met blokjes van drie bytes kop (type + lengte) en dan de lading.

* ``0x00``  verbinding beeindigen
* ``0x01``  UUID van het gesprek (16 bytes)
* ``0x03``  DTMF-toets (1 byte ascii)
* ``0x10``  audio: signed linear 16-bit, 8 kHz, mono, little-endian

Wij sturen alleen ``0x10`` terug, in blokjes van 20 ms (320 bytes), netjes op
tempo. Sneller sturen laat Asterisk zijn buffer vollopen en dan hapert de stem.

Zelf bellen gaat via de Asterisk Manager Interface: een regelgebaseerd
tekstprotocol op poort 5038. We sturen één ``Originate`` en lezen het antwoord.

Barge-in
--------
De ``Gesprek``-klasse leest altijd van de socket in een achtergrond-draad. Zo
kunnen lezen (gesprek volgen) en schrijven (spreken) tegelijk plaatsvinden
zonder dat de socket gedeeld wordt over meerdere threads. Zodra de luisteraar
een signaal boven de drempel stuurt terwijl Jarvis aan het spreken is, zet de
leesdraad een Event; ``zeg()`` stopt dan zodra het huidige 20 ms-blokje klaar
is.
"""
import array
import queue
import socket
import threading
import time

TYPE_EINDE = 0x00
TYPE_UUID  = 0x01
TYPE_DTMF  = 0x03
TYPE_AUDIO = 0x10

FRAME_MS    = 20
FRAME_BYTES = 320  # 8 kHz * 2 bytes * 20 ms


class AudioSocketFout(RuntimeError):
    pass


def maak_audio_blok(slin: bytes) -> bytes:
    return bytes([TYPE_AUDIO]) + len(slin).to_bytes(2, "big") + slin


class AudioSocketServer:
    """Luistert op een TCP-poort waarop Asterisk gesprekken aankondigt."""

    def __init__(self, host, poort, bij_gesprek, log=print):
        self.host = host
        self.poort = poort
        self.bij_gesprek = bij_gesprek
        self.log = log
        self._stop = threading.Event()
        self._sok = None
        self._draden = []

    def start(self):
        self._sok = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sok.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sok.bind((self.host, self.poort))
        self._sok.listen(8)
        self._sok.settimeout(1.0)
        draad = threading.Thread(target=self._lus, name="audiosocket", daemon=True)
        draad.start()
        self._draden.append(draad)
        self.log("telefoon: luistert op %s:%d (AudioSocket)" % (self.host, self.poort))

    def _lus(self):
        while not self._stop.is_set():
            try:
                verbinding, adres = self._sok.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            verbinding.settimeout(1.0)
            draad = threading.Thread(
                target=self._veilig, args=(verbinding, adres), daemon=True
            )
            draad.start()
            self._draden.append(draad)

    def _veilig(self, verbinding, adres):
        try:
            self.bij_gesprek(Gesprek(verbinding, adres, self.log))
        except Exception as fout:
            self.log("telefoon: gesprek van %s eindigde met fout: %r" % (adres[0], fout))
        finally:
            try:
                verbinding.close()
            except OSError:
                pass

    def stop(self):
        self._stop.set()
        try:
            self._sok.close()
        except (AttributeError, OSError):
            pass


class Gesprek:
    """Eén telefoongesprek: audio erin, audio eruit, op tempo.

    De leesdraad leest altijd van de socket en zet audio-frames in een
    wachtrij. Zo kunnen zeg() (schrijven) en lees() (wachtrij) veilig tegelijk
    lopen: de socket heeft maar één lezer (de leesdraad) en maar één schrijver
    (zeg() vanuit de hoofddraad), wat exact overeenkomt met hoe TCP werkt.

    Barge-in: de leesdraad zet _barge_in als de beller boven de drempel komt.
    zeg() stopt dan na het huidige 20 ms-blokje.
    """

    def __init__(self, verbinding, adres, log=print, drempel=450):
        self.verbinding = verbinding
        self.adres = adres
        self.log = log
        self.uuid = ""
        self._schrijfslot  = threading.Lock()
        self._spreekslot   = threading.Lock()
        self.gestopt       = False
        self.dtmf          = queue.Queue()
        self._inkomst      = queue.Queue(maxsize=500)   # ~10 s buffer
        self._barge_in     = threading.Event()
        self._barge_in_drempel = drempel
        # leesdraad starten nadat socket-timeout al is gezet door AudioSocketServer
        self._leesdraad = threading.Thread(
            target=self._lees_lus, name="audiolees", daemon=True
        )
        self._leesdraad.start()

    # --------------------------------------------------------------- leesdraad

    def _lees_lus(self):
        """Enige thread die van de socket leest."""
        buf = b""
        while not self.gestopt:
            # haal data op
            try:
                brok = self.verbinding.recv(8192)
            except socket.timeout:
                # geen data; zet stilte-markering in wachtrij voor de luister-lus
                try:
                    self._inkomst.put_nowait(("stilte", b""))
                except queue.Full:
                    pass
                continue
            except OSError:
                break
            if not brok:
                break
            buf += brok
            # parseer alle complete berichten in de buffer
            while len(buf) >= 3:
                soort = buf[0]
                lengte = int.from_bytes(buf[1:3], "big")
                if len(buf) < 3 + lengte:
                    break
                lading = buf[3:3 + lengte]
                buf = buf[3 + lengte:]
                if soort == TYPE_UUID:
                    self.uuid = lading.hex()
                elif soort == TYPE_DTMF:
                    try:
                        self.dtmf.put_nowait(lading.decode("ascii", "ignore"))
                    except queue.Full:
                        pass
                    # DTMF 0 = ophangen
                    if lading == b"0":
                        self.gestopt = True
                        return
                elif soort == TYPE_EINDE:
                    self.gestopt = True
                    return
                elif soort == TYPE_AUDIO:
                    if self._rms(lading) > self._barge_in_drempel:
                        self._barge_in.set()
                    try:
                        self._inkomst.put_nowait((TYPE_AUDIO, lading))
                    except queue.Full:
                        pass   # volle buffer: gooi frame weg

        self.gestopt = True
        # wekker voor lees() dat op de wachtrij staat te wachten
        try:
            self._inkomst.put_nowait(None)
        except queue.Full:
            pass

    # --------------------------------------------------------------- lezen (wachtrij)

    def lees(self, time_out=0.5):
        """Volgend bericht uit de wachtrij; ("stilte", b"") bij lege buffer."""
        try:
            frame = self._inkomst.get(timeout=time_out)
            if frame is None:
                self.gestopt = True
                return None
            return frame
        except queue.Empty:
            return ("stilte", b"")

    def verwerk(self, bericht):
        """Compatibiliteitslaag voor bestaande aanroepen buiten de leesdraad."""
        if bericht is None:
            self.gestopt = True
            return None
        return bericht

    def leeg_invoer(self):
        """Gooi alles weg wat nog in de wachtrij staat.

        Aanroepen vóórdat je gaat luisteren. Zonder dit begint het luisteren met
        de echo van onze eigen stem (plus stilte-markeringen) die zich tijdens
        het spreken heeft opgehoopt.
        """
        while True:
            try:
                self._inkomst.get_nowait()
            except queue.Empty:
                break

    # ----------------------------------------------------- barge-in

    def barge_in(self) -> bool:
        """True als de beller nu spreekt (boven de drempel). Gebruik als stopbaar."""
        return self._barge_in.is_set()

    def reset_barge_in(self):
        """Verwijder het barge-in-signaal; aanroepen vóórdat je gaat luisteren."""
        self._barge_in.clear()

    # --------------------------------------------------------------- schrijven

    def zeg(self, slin: bytes, stopbaar=None) -> bool:
        """Speel audio af op tempo. Stopt vroeg als stopbaar() True geeft.

        Geeft True terug als het helemaal afgespeeld is, anders False.
        """
        if not slin:
            return True
        with self._spreekslot:
            begin = time.monotonic()
            gezonden = 0
            for i in range(0, len(slin), FRAME_BYTES):
                blok = slin[i:i + FRAME_BYTES]
                if len(blok) < FRAME_BYTES:
                    blok = blok + b"\0" * (FRAME_BYTES - len(blok))
                if self.gestopt or (stopbaar and stopbaar()):
                    return False
                try:
                    with self._schrijfslot:
                        self.verbinding.sendall(maak_audio_blok(blok))
                except OSError as fout:
                    self.log("audio versturen mislukte na %d blokken: %r" % (gezonden, fout))
                    self.gestopt = True
                    return False
                gezonden += 1
                doel  = begin + gezonden * FRAME_MS / 1000.0
                wacht = doel - time.monotonic()
                if wacht > 0:
                    time.sleep(wacht)
        return True

    def hang_op(self):
        self.gestopt = True
        try:
            with self._schrijfslot:
                self.verbinding.sendall(bytes([TYPE_EINDE, 0, 0]))
        except OSError:
            pass

    # --------------------------------------------------------------- hulp

    @staticmethod
    def _rms(lading: bytes) -> int:
        """Ruwe luidheid (RMS) van een blokje 8 kHz slin."""
        if len(lading) < 2:
            return 0
        waarden = array.array("h")
        waarden.frombytes(lading[: len(lading) - (len(lading) % 2)])
        if not waarden:
            return 0
        som = 0
        n   = 0
        for i in range(0, len(waarden), 4):
            som += waarden[i] * waarden[i]
            n   += 1
        return int((som / max(n, 1)) ** 0.5)


class AsteriskAMI:
    """Klein stukje AMI: genoeg om een gesprek op te zetten."""

    def __init__(self, host, poort, gebruiker, wachtwoord, log=print):
        self.host      = host
        self.poort     = poort
        self.gebruiker = gebruiker
        self.wachtwoord = wachtwoord
        self.log       = log

    def _verbind(self, time_out=8):
        sok = socket.create_connection((self.host, self.poort), timeout=time_out)
        sok.settimeout(time_out)
        bestand = sok.makefile("rwb", buffering=0)
        begroeting = bestand.readline().decode("utf-8", "replace")
        if "Asterisk Call Manager" not in begroeting:
            sok.close()
            raise AudioSocketFout("geen AMI-begroeting van %s:%d" % (self.host, self.poort))
        self._stuur(bestand, {
            "Action":   "Login",
            "Username": self.gebruiker,
            "Secret":   self.wachtwoord,
            "Events":   "off",
        })
        antwoord = self._lees_antwoord(bestand)
        if antwoord.get("Response") != "Success":
            sok.close()
            raise AudioSocketFout("AMI-login geweigerd: %s" % antwoord.get("Message", "?"))
        return sok, bestand

    @staticmethod
    def _stuur(bestand, velden):
        regels = "".join("%s: %s\r\n" % (k, v) for k, v in velden.items())
        bestand.write((regels + "\r\n").encode())

    @staticmethod
    def _lees_antwoord(bestand, tijd=15):
        velden = {}
        eind   = time.time() + tijd
        while time.time() < eind:
            regel = bestand.readline()
            if not regel:
                break
            regel = regel.decode("utf-8", "replace").strip()
            if not regel:
                if velden:
                    return velden
                continue
            if ":" in regel:
                sleutel, _, waarde = regel.partition(":")
                velden[sleutel.strip()] = waarde.strip()
        return velden

    def bel(self, nummer, context="jarvis-melding", wachtrij="s", beller="", variabelen=None):
        """Zet een gesprek op naar ``nummer`` en laat de dialplan-context lopen."""
        sok, bestand = self._verbind()
        try:
            velden = {
                "Action":   "Originate",
                "Channel":  "PJSIP/%s@trunk" % nummer,
                "Context":  context,
                "Exten":    wachtrij,
                "Priority": "1",
                "Timeout":  "45000",
                "Async":    "true",
                "ActionID": "jarvis-%d" % int(time.time()),
            }
            if beller:
                velden["CallerID"] = beller
            for sleutel, waarde in (variabelen or {}).items():
                velden["Variable"] = "%s=%s" % (sleutel, waarde)
            self._stuur(bestand, velden)
            antwoord = self._lees_antwoord(bestand)
            gelukt   = antwoord.get("Response") == "Success"
            if not gelukt:
                self.log("AMI: bellen naar %s geweigerd: %s" % (nummer, antwoord.get("Message", "?")))
            return gelukt, antwoord.get("Message", "")
        finally:
            try:
                self._stuur(bestand, {"Action": "Logoff"})
            except OSError:
                pass
            sok.close()

    def gezondheid(self, time_out=5):
        try:
            sok, bestand = self._verbind(time_out)
        except Exception as fout:
            return {"klaar": False, "fout": str(fout)[:200]}
        try:
            self._stuur(bestand, {"Action": "Ping"})
            antwoord = self._lees_antwoord(bestand, tijd=5)
            return {"klaar": antwoord.get("Response") == "Success"}
        finally:
            sok.close()


def slin_naar_wav(slin: bytes, pad: str):
    """Schrijf raw slin (8 kHz, 16-bit, mono) als WAV-bestand."""
    import struct
    n     = len(slin)
    kop   = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + n, b"WAVE",
        b"fmt ", 16, 1, 1,     # PCM, mono
        8000, 8000 * 2, 2, 16,  # samplerate, byterate, block, bits
        b"data", n,
    )
    with open(pad, "wb") as f:
        f.write(kop + slin)
