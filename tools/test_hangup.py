"""Bewijst dat een hapering in de spraaklaag het gesprek niet meer beëindigt,
en dat de streaminglus (die eerder met een NameError doodliep) nu écht zinnen
splitst en uitspreekt.

De oorspronkelijke fout: jarvisd.py riep ``_re.search`` aan terwijl het bestand
``import re`` doet. Elke beurt na de begroeting stierf daardoor met een
NameError, en de oproep viel weg met de vraag van de beller als laatste regel.
"""
import sys
import os
import tempfile
import urllib.error

sys.path.insert(0, "/home/hermes/werdens-jarvis")

from jarvis.config import Config
from jarvis.stem import Stem, StemFout
from jarvis.jarvisd import Jarvis

ok = True
def check(naam, voorwaarde):
    global ok
    ok = ok and voorwaarde
    print("  %-58s %s" % (naam, "OK" if voorwaarde else "**FOUT**"))

# ---------------------------------------------------------------- 1. Stem
print("1. Stem.tts / Stem.stt zetten ruwe fouten om in StemFout")
cfg = Config({
    "JARVIS_STEM": "remote",
    "JARVIS_TTS_URL": "http://127.0.0.1:1/v1",
    "JARVIS_STT_URL": "http://127.0.0.1:1/v1",
})
stem = Stem(cfg)
try:
    stem.tts("hallo"); check("tts() gooit StemFout", False)
except StemFout: check("tts() gooit StemFout bij onbereikbare laag", True)
except Exception as fout: check("tts() gooit StemFout (kreeg %r)" % (fout,), False)

with tempfile.TemporaryDirectory() as d:
    pad = os.path.join(d, "x.wav"); open(pad, "wb").write(b"\0" * 1000)
    try:
        stem.stt(pad); check("stt() gooit StemFout", False)
    except StemFout: check("stt() gooit StemFout bij onbereikbare laag", True)
    except Exception as fout: check("stt() gooit StemFout (kreeg %r)" % (fout,), False)

# --------------------------------------------------------------- nep-objecten
class NepGesprek:
    def __init__(self): self.gestopt = False; self.uitgesproken = []
    def reset_barge_in(self): pass
    def barge_in(self): return False
    def leeg_invoer(self): pass
    def zeg(self, slin, stopbaar=None): self.uitgesproken.append(len(slin)); return True
    def hang_op(self): self.gestopt = True

class KapotteStem:
    """tts() gooit precies de fout die de oproep liet sterven."""
    def tts(self, tekst): raise urllib.error.URLError("remote spraaklaag plat")
    def stt(self, pad): raise urllib.error.HTTPError("u", 503, "weg", {}, None)

class GoedeStem:
    """TTS levert 20 ms stilte; we tellen alleen dat er gesproken wordt."""
    def tts(self, tekst): return b"\0" * 320
    def stt(self, pad): return ""

class NepBrein:
    def __init__(self, zinnen): self.zinnen = zinnen
    def reset(self): pass
    def stroom(self, vraag):
        for z in self.zinnen:
            yield z

# ------------------------------------------- 2. Jarvis._zeg vangt alles af
print("2. Jarvis._zeg overleeft een kapotte TTS")
cfg2 = Config({"JARVIS_STEM": "lokaal"})
j = Jarvis(cfg2); j.stem = KapotteStem(); j.brein = NepBrein(["x."])
try:
    j._zeg(NepGesprek(), "begroeting")
    check("_zeg() gooit geen fout door naar de gesprekslus", True)
except Exception as fout:
    check("_zeg() gooit niets (%r)" % (fout,), False)

# --------------------------------- 3. _zeg_stroom: kapotte tts -> zin overslaan
print("3. _zeg_stroom slaat een mislukte zin over i.p.v. de oproep te doden")
j.stem = KapotteStem(); j.brein = NepBrein(["Dit is een antwoord."])
try:
    antwoord, sec = j._zeg_stroom(NepGesprek(), {"beurten": []}, "vraag")
    check("_zeg_stroom() geeft antwoord terug zonder op te gooien", bool(antwoord))
    check("_zeg_stroom() bewaart de tekst voor de geschiedenis", "antwoord" in antwoord)
except Exception as fout:
    check("_zeg_stroom() gooit niets (%r)" % (fout,), False)

# ------------------- 4. de streaminglus splitst en spreekt zinnen (de echte fix)
print("4. De streaminglus splitst zinnen en spreekt ze uit (was: NameError op _re)")
j.stem = GoedeStem()
j.brein = NepBrein(["Eerste zin. ", "Tweede zin! ", "En een derde."])
g = NepGesprek()
try:
    antwoord, sec = j._zeg_stroom(g, {"beurten": []}, "vraag")
    check("_zeg_stroom() loopt door zonder NameError", True)
    check("er zijn meerdere stukken audio uitgesproken", len(g.uitgesproken) >= 3)
    check("de volledige tekst is bewaard", "derde" in antwoord)
except Exception as fout:
    check("_zeg_stroom() loopt door zonder NameError (%r)" % (fout,), False)

print()
print("RESULTAAT:", "ALLES OK" if ok else "*** ER IS NOG EEN FOUT ***")
sys.exit(0 if ok else 1)
