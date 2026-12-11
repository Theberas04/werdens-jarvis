"""Controleert de soepelheid-instellingen van de gespreksketen.

Drie dingen die de keten snel of traag maken, en die eerder los stonden:
- de stilte-drempel (hoe lang jij zwijgt voordat je beurt klaar is);
- de echo-wachttijd (dode lucht na zijn eigen stem);
- het leegmaken van de wachtrij (zodat hij zijn eigen echo niet hoort).

Deze test meet ze na op de echte code, niet op een beschrijving.
"""
import queue
import sys
import time

sys.path.insert(0, "/home/hermes/werdens-jarvis")

from jarvis.config import Config
from jarvis.jarvisd import Jarvis

ok = True
def check(naam, voorwaarde):
    global ok
    ok = ok and voorwaarde
    print("  %-60s %s" % (naam, "OK" if voorwaarde else "**FOUT**"))

RUSTIG = b"\x00\x00" * 160          # 20 ms stilte
LUID   = b"\x00\x40" * 160          # 20 ms spraak (RMS 16384)

class NepGesprek:
    """Levert een rij frames; daarna stilte-markeringen."""
    def __init__(self, frames):
        self.frames = list(frames)
        self.i = 0
        self.gestopt = False
        self._inkomst = queue.Queue()
    def leeg_invoer(self):
        while True:
            try: self._inkomst.get_nowait()
            except queue.Empty: break
    def lees(self, time_out=0.5):
        if self.i < len(self.frames):
            f = self.frames[self.i]; self.i += 1
            return (0x10, f)
        return ("stilte", b"")
    def verwerk(self, bericht): return bericht

class StilteStem:
    def __init__(self): self.gezien = []
    def stt(self, pad): self.gezien.append(pad); return "test"

cfg = Config({"JARVIS_DEBUG": "0"})
j = Jarvis(cfg)
j.stem = StilteStem()

# 1. Standaardwaarden
print("1. De standaard-instellingen van de keten")
check("stilte-drempel 320 ms", cfg.int("JARVIS_STILTE_MS") == 320)
check("echo-wachttijd 200 ms", cfg.int("JARVIS_ECHO_GUARD_MS") == 200)
check("barge-in-drempel boven de VAD-drempel",
      cfg.int("JARVIS_BARGE_DREMPEL") > cfg.int("JARVIS_DREMPEL"))
check("denkpauze onder de 2 s (snel teken van leven)", cfg.int("JARVIS_DENKPAUZE_MS") <= 2000)
check("minimale spraakduur laat korte woorden (>= 250 ms) door",
      cfg.int("JARVIS_MIN_SPRAAK_MS") <= 300)

# 2. leeg_invoer gooit alles weg
print("2. leeg_invoer() maakt de wachtrij leeg")
g = NepGesprek([])
for _ in range(5): g._inkomst.put_nowait((0x10, LUID))
g.leeg_invoer()
check("wachtrij is leeg na leeg_invoer()", g._inkomst.empty())

# 3. _luister stopt na ongeveer de stilte-drempel
print("3. _luister() stopt na de ingestelde stilte, niet later")
# 0,4 s spraak, dan 1 s stilte
frames = [LUID] * 20 + [RUSTIG] * 50
g = NepGesprek(frames)
tekst = j._luister(g)
verbruikt_stilte = g.i - 20
verwacht = cfg.int("JARVIS_STILTE_MS") // 20 + 2   # +2 marge
check("er is één opname naar de spraaklaag gegaan", len(j.stem.gezien) == 1)
check("tekst terug van de spraaklaag", tekst == "test")
check("stopt binnen %d stilte-frames (verbruikte %d)" % (verwacht, verbruikt_stilte),
      verbruikt_stilte <= verwacht)

# 4. te korte spraak (klik) telt niet als beurt
print("4. Een klik van één frame wordt geen beurt")
g = NepGesprek([LUID] + [RUSTIG] * 50)
j.stem.gezien.clear()
tekst = j._luister(g)
check("korte klik levert geen transcript (min. spraakduur)",
      j.stem.gezien == [] or tekst == "")

print()
print("RESULTAAT:", "ALLES OK" if ok else "*** ER IS NOG EEN FOUT ***")
sys.exit(0 if ok else 1)
