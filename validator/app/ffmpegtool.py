"""Stand-in for CardForge's ffmpegtool.py: the checker only reads which names api.draw / api.poster offer, it never draws."""
def available(*a, **k):
    raise RuntimeError('stand-in')

