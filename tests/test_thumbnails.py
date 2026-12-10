from e2v import pipeline


class FakeState:
    def __init__(self, data):
        self.data = data

    def get(self, key):
        return self.data.get(key, {"uploads": {}, "tasks": {}, "thumbnails": {}})


def _row(key):
    return {"key": key, "symbol": key.split("|")[0] + ".TO", "earnings_date": key.split("|")[1]}


def test_missing_thumbnails_explainers_first_and_skips_done():
    state = FakeState({
        "AA|2026-12-01": {"uploads": {"explainer": "a1", "short": "a2"}, "tasks": {},
                          "thumbnails": {"explainer": "explainer_thumbnail.jpg"}},
        "BB|2026-12-02": {"uploads": {"explainer": "b1", "short": "b2"}, "tasks": {},
                          "thumbnails": {}},
        "CC|2026-12-03": {"uploads": {}, "tasks": {}, "thumbnails": {}},
    })
    rows = [_row("AA|2026-12-01"), _row("BB|2026-12-02"), _row("CC|2026-12-03")]
    todo = [(r["key"], kind, vid) for r, kind, vid in pipeline.missing_thumbnails(rows, state)]
    assert todo == [("BB|2026-12-02", "explainer", "b1"),
                    ("AA|2026-12-01", "short", "a2"),
                    ("BB|2026-12-02", "short", "b2")]


def test_missing_thumbnails_force_redoes_all():
    state = FakeState({"AA|2026-12-01": {"uploads": {"explainer": "a1"}, "tasks": {},
                                         "thumbnails": {"explainer": "explainer_thumbnail.jpg"}}})
    todo = pipeline.missing_thumbnails([_row("AA|2026-12-01")], state, force=True)
    assert [(k, v) for _, k, v in todo] == [("explainer", "a1")]
