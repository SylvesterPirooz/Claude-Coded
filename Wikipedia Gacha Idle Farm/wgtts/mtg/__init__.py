"""MTG mode: skin Magic: The Gathering cards in TTS as playable Magic cards whose name, art
and flavor text come from WikiGacha cards (mechanics stay exactly as Scryfall's Oracle data).

Modules:
    model      shared dataclasses (StateDesc/CardDesc/ObjectDesc in, FacePlan/ObjectApply out)
    scryfall   identify TTS card states + cached, rate-limited Scryfall lookups + faces()
    selfref    rename a card's references to itself in its rules text (CR 201.5/201.6)
    plan       plan_request(objects, collection, rng) -> Plan (WG assignment, faces, report)
    render     render_face(FacePlan) -> 409x585 image
    pipeline   skin/watch orchestration (describe -> plan -> render -> sheets -> apply)

Importing the package is cheap: submodules are imported on demand.
"""
