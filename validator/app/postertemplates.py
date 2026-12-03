"""Stand-in for CardForge's postertemplates.py: the checker only reads which names api.draw / api.poster offer, it never draws."""
W, H = 1000, 1500

def picture_ok(*a, **k):
    raise RuntimeError('stand-in')

def tdir():
    raise RuntimeError('stand-in')

