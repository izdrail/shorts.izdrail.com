from app.services.hyperframes.builder import ensure_font_faces


def test_adds_missing_faces_and_skips_generics():
    doc = "<template><style>\n#root{font-family:'Space Mono',monospace}\n.d{font-family:'VT323',sans-serif}\n</style></template>"
    out = ensure_font_faces(doc)
    assert "@font-face { font-family:'VT323'" in out and "@font-face { font-family:'Space Mono'" in out
    assert "font-family:'monospace'" not in out and "font-family:'sans-serif'" not in out


def test_idempotent_and_respects_existing_bake():
    doc = ("<template><style>\n@font-face { font-family:'VT323'; src:local('VT323'); }\n"
           ".d{font-family:'VT323',sans-serif}\n</style></template>")
    assert ensure_font_faces(doc) == doc
    once = ensure_font_faces("<style>.a{font-family:'Anton',serif}</style>")
    assert ensure_font_faces(once) == once
