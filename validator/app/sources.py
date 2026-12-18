"""Stand-in for CardForge's sources.py: the checker only reads which names api.draw / api.poster offer, it never draws."""
def duration(*a, **k):
    raise RuntimeError('stand-in')

def grab(*a, **k):
    raise RuntimeError('stand-in')

def gray_frames(*a, **k):
    raise RuntimeError('stand-in')

