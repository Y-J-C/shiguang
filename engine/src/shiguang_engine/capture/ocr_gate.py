def decide_ocr(identity_matched, evidence, *, minimum_characters=80):
    readable = sum(character.isalnum() for character in evidence.text)
    if identity_matched and evidence.complete and not evidence.visual and readable >= minimum_characters:
        return "skip"
    return "run"
