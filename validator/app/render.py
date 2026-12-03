"""Stand-in for CardForge's render.py: the checker only reads which names api.draw / api.poster offer, it never draws."""
def get_font(*a, **k):
    raise RuntimeError('stand-in')

def cover(*a, **k):
    raise RuntimeError('stand-in')

def text_block(*a, **k):
    raise RuntimeError('stand-in')

def line_width(*a, **k):
    raise RuntimeError('stand-in')

def word_gap(*a, **k):
    raise RuntimeError('stand-in')

def reword_season(*a, **k):
    raise RuntimeError('stand-in')

def hex_rgb(*a, **k):
    raise RuntimeError('stand-in')

def glyph_safe(*a, **k):
    raise RuntimeError('stand-in')

def font_index(*a, **k):
    raise RuntimeError('stand-in')

