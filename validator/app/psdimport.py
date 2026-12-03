"""Stand-in for CardForge's psdimport.py: the checker only reads which names api.draw / api.poster offer, it never draws."""
def _text_spec(*a, **k):
    raise RuntimeError('stand-in')

