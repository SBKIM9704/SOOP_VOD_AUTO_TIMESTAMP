import pytest

import soopts.analyzers.identify as identify_module
from soopts.analyzers.identify import (
    ARTIST_STRONG,
    MATCH_THRESHOLD,
    CatalogEntry,
    LyricsGuess,
    ScoredEntry,
    _build_disambiguation_shortlist,
    disambiguate_with_llm,
    guess_from_lyrics,
    identify_song,
    looks_meaningless,
    match_catalog,
    parse_song_guess_json,
    resolve_song_match,
)


def test_looks_meaningless_short_lyrics():
    assert looks_meaningless("don't worry")  # <30자


def test_looks_meaningless_hallucination_repeat():
    # 길이는 30자 이상이지만 단어가 2종류뿐인 STT 환각 패턴
    assert looks_meaningless("hello world hello world hello world hello")


def test_looks_meaningless_real_lyrics_passes():
    assert not looks_meaningless("don't worry about your size, chubby girls chubby girls")


def test_parse_song_guess_json_not_song():
    assert parse_song_guess_json('{"is_song": false, "title": null, "artist": null}') == (
        LyricsGuess(is_song=False)
    )


def test_parse_song_guess_json_song_with_title_and_artist():
    text = '{"is_song": true, "title": "All About That Bass", "artist": "Meghan Trainor"}'
    assert parse_song_guess_json(text) == LyricsGuess(
        is_song=True, title="All About That Bass", artist="Meghan Trainor"
    )


def test_parse_song_guess_json_song_true_but_title_unknown():
    text = '{"is_song": true, "title": null, "artist": null}'
    assert parse_song_guess_json(text) == LyricsGuess(is_song=True, title=None, artist=None)


def test_parse_song_guess_json_missing_is_song_key_returns_none():
    assert parse_song_guess_json('{"title": "x", "artist": "y"}') is None


def test_parse_song_guess_json_strips_code_fence():
    text = '```json\n{"is_song": true, "title": "매직 카펫 라이드", "artist": "쿨"}\n```'
    assert parse_song_guess_json(text) == LyricsGuess(
        is_song=True, title="매직 카펫 라이드", artist="쿨"
    )


def test_parse_song_guess_json_invalid_returns_none():
    assert parse_song_guess_json("모르겠습니다") is None


def test_match_catalog_finds_alias():
    catalog = [
        CatalogEntry(song_id="1", title="매직 카펫 라이드", artist="쿨", aliases=["Magic Carpet Ride"]),
        CatalogEntry(song_id="2", title="All About That Bass", artist="Meghan Trainor"),
    ]
    entry, score = match_catalog("Magic Carpet Ride", "Cool", catalog)
    assert entry.song_id == "1"
    assert score > 85


def test_match_catalog_no_match_low_score():
    catalog = [CatalogEntry(song_id="1", title="매직 카펫 라이드", artist="쿨")]
    entry, score = match_catalog("Some Totally Unrelated Song", "Nobody", catalog)
    assert score < 85


def test_match_catalog_artist_alone_cannot_win():
    """실제 프로덕션 버그 재현: 아티스트만 강하게 일치해도 제목이 완전히 다른 곡에
    매칭돼서는 안 된다(과거엔 "애타는 마음"/"이름에게"가 둘 다 아이유의 "unlucky"로
    100% 확신 매칭되는 사고가 있었다)."""
    catalog = [CatalogEntry(song_id="unlucky-song", title="unlucky", artist="아이유")]
    for guessed_title in ("애타는 마음", "이름에게"):
        entry, score = match_catalog(guessed_title, "아이유", catalog)
        assert score < MATCH_THRESHOLD


def test_match_catalog_uses_original_title():
    catalog = [
        CatalogEntry(song_id="1", title="Unrelated Display Name", original_title="기다리다"),
    ]
    entry, score = match_catalog("기다리다", "", catalog)
    assert entry.song_id == "1"
    assert score > MATCH_THRESHOLD


def test_match_catalog_artist_only_tiebreaks_between_equal_titles():
    catalog = [
        CatalogEntry(song_id="a", title="눈사람", artist="정승환"),
        CatalogEntry(song_id="b", title="눈사람", artist="벤"),
    ]
    entry, score = match_catalog("눈사람", "정승환", catalog)
    assert entry.song_id == "a"
    # 제목이 아예 다르면 아티스트가 완벽히 일치해도 이기지 못한다.
    entry, score = match_catalog("완전히 다른 제목", "정승환", catalog)
    assert score < MATCH_THRESHOLD


def test_match_catalog_prefers_full_title_over_subset():
    """실제 프로덕션 버그 재현(2026-07-24, VOD 201651295): token_set_ratio는 여분 토큰을
    무시해 부분집합 제목에도 100을 준다. "애타는 마음"이 카탈로그의 "마음"과 "애타는 마음"
    양쪽에 100으로 걸리고 artist("울랄라세션, 아이유" 대 "아이유")까지 100 동점이라, 승자가
    카탈로그 순서로 정해져 잘못된 곡명이 유튜브 합본 오버레이에 박혔다."""
    wrong = CatalogEntry(song_id="mind", title="마음", artist="아이유")
    right = CatalogEntry(song_id="aetaneun", title="애타는 마음", artist="울랄라세션, 아이유")
    # 카탈로그 순서가 결과를 바꾸지 못해야 한다.
    for catalog in ([wrong, right], [right, wrong]):
        entry, score = match_catalog("애타는 마음", "울랄라세션, 아이유", catalog)
        assert entry.song_id == "aetaneun"
        assert score >= MATCH_THRESHOLD
    # 반대 방향도 성립한다 — 짧은 쪽이 정답이면 짧은 쪽이 이긴다.
    entry, _ = match_catalog("마음", "아이유", [right, wrong])
    assert entry.song_id == "mind"


def test_match_catalog_subset_title_still_matches_when_alone():
    """부분집합이라고 매칭 자체를 막지는 않는다 — 동점자를 가를 때만 뒤로 밀린다.
    카탈로그에 "마음"밖에 없으면 "애타는 마음"은 여전히 거기에 붙어야 한다(관대함 유지)."""
    catalog = [CatalogEntry(song_id="mind", title="마음", artist="아이유")]
    entry, score = match_catalog("애타는 마음", "아이유", catalog)
    assert entry.song_id == "mind"
    assert score >= MATCH_THRESHOLD


def test_build_disambiguation_shortlist_excludes_zero_title_score():
    # 실제 버그 패턴: artist는 완벽히 일치하지만 title은 0점 — 절대 후보에 들면 안 된다.
    bug_pattern = ScoredEntry(CatalogEntry(song_id="x", title="unlucky"), 0.0, 100.0)
    weak_but_plausible = ScoredEntry(CatalogEntry(song_id="y", title="기다리다"), 40.0, ARTIST_STRONG)
    shortlist = _build_disambiguation_shortlist([bug_pattern, weak_but_plausible])
    song_ids = [s.entry.song_id for s in shortlist]
    assert "x" not in song_ids
    assert "y" in song_ids


def test_build_disambiguation_shortlist_empty_when_no_scores():
    assert _build_disambiguation_shortlist([]) == []


class _FakeGroqResponse:
    def __init__(self, content: str):
        self.choices = [type("Choice", (), {"message": type("Msg", (), {"content": content})()})]


class _FakeGroqClient:
    def __init__(self, content: str, *, api_key=None):
        self._content = content

    @property
    def chat(self):
        client = self

        class _Completions:
            def create(self, **kwargs):
                return _FakeGroqResponse(client._content)

        return type("Chat", (), {"completions": _Completions()})()


def _fake_groq_factory(content: str):
    def _make(api_key=None):
        return _FakeGroqClient(content, api_key=api_key)

    return _make


def test_disambiguate_with_llm_picks_index(monkeypatch):
    pytest.importorskip("groq")
    monkeypatch.setattr("groq.Groq", _fake_groq_factory('{"index": 1}'))
    shortlist = [
        ScoredEntry(CatalogEntry(song_id="a", title="A"), 40.0, 0.0),
        ScoredEntry(CatalogEntry(song_id="b", title="B"), 35.0, 0.0),
    ]
    choice = disambiguate_with_llm("가사...", shortlist)
    assert choice.entry.song_id == "b"


def test_disambiguate_with_llm_null_index_returns_none(monkeypatch):
    pytest.importorskip("groq")
    monkeypatch.setattr("groq.Groq", _fake_groq_factory('{"index": null}'))
    shortlist = [ScoredEntry(CatalogEntry(song_id="a", title="A"), 40.0, 0.0)]
    assert disambiguate_with_llm("가사...", shortlist) is None


def test_disambiguate_with_llm_empty_shortlist_returns_none_without_calling_groq():
    assert disambiguate_with_llm("가사...", []) is None


def test_resolve_song_match_uses_llm_pick_for_ambiguous_case(monkeypatch):
    catalog = [CatalogEntry(song_id="picked", title="기다리다", artist="윤하")]
    picked = ScoredEntry(catalog[0], 40.0, 100.0)
    monkeypatch.setattr(identify_module, "disambiguate_with_llm", lambda *a, **k: picked)
    result = resolve_song_match("기다렷다", "윤하", "가사...", True, catalog)
    assert result.song_id == "picked"
    assert result.identify_status == "auto_matched"


def test_resolve_song_match_falls_back_to_needs_review_when_llm_unsure(monkeypatch):
    catalog = [CatalogEntry(song_id="unlucky-song", title="unlucky", artist="아이유")]
    monkeypatch.setattr(identify_module, "disambiguate_with_llm", lambda *a, **k: None)
    result = resolve_song_match("애타는 마음", "아이유", "가사...", True, catalog)
    assert result.song_id is None
    assert result.identify_status == "needs_review"


def test_guess_from_lyrics_short_circuits_on_meaningless_without_calling_groq():
    # looks_meaningless가 True면 `from groq import Groq` 자체를 실행하지 않고 곧바로
    # None을 반환해야 한다 — groq 미설치 환경에서도 이 테스트는 통과해야 한다.
    assert guess_from_lyrics("hi") is None


def test_guess_from_lyrics_parses_is_song_false(monkeypatch):
    pytest.importorskip("groq")
    monkeypatch.setattr("groq.Groq", _fake_groq_factory('{"is_song": false}'))
    guess = guess_from_lyrics("가사 왜 표시해놓은거 어디갔지? 어디갔냐? 저장을 안였나?")
    assert guess == LyricsGuess(is_song=False)


def test_guess_from_lyrics_parses_song_with_title(monkeypatch):
    pytest.importorskip("groq")
    monkeypatch.setattr(
        "groq.Groq", _fake_groq_factory('{"is_song": true, "title": "기다리다", "artist": "윤하"}')
    )
    guess = guess_from_lyrics("이 정도면 30자는 충분히 넘긴 실제 가사 텍스트입니다 그렇죠")
    assert guess == LyricsGuess(is_song=True, title="기다리다", artist="윤하")


def test_identify_song_returns_none_when_confidently_not_a_song(monkeypatch):
    monkeypatch.setattr(
        identify_module, "guess_from_lyrics", lambda *a, **k: LyricsGuess(is_song=False)
    )
    assert identify_song("가사...", True, []) is None


def test_identify_song_needs_review_when_song_but_title_unknown(monkeypatch):
    monkeypatch.setattr(
        identify_module, "guess_from_lyrics",
        lambda *a, **k: LyricsGuess(is_song=True, title=None),
    )
    result = identify_song("가사...", True, [])
    assert result.song_id is None
    assert result.identify_status == "needs_review"


def test_identify_song_needs_review_when_guess_fails(monkeypatch):
    monkeypatch.setattr(identify_module, "guess_from_lyrics", lambda *a, **k: None)
    result = identify_song("가사...", True, [])
    assert result.song_id is None
    assert result.identify_status == "needs_review"


def test_identify_song_resolves_via_catalog_when_song_with_title(monkeypatch):
    catalog = [CatalogEntry(song_id="picked", title="기다리다", artist="윤하")]
    monkeypatch.setattr(
        identify_module, "guess_from_lyrics",
        lambda *a, **k: LyricsGuess(is_song=True, title="기다리다", artist="윤하"),
    )
    result = identify_song("가사...", True, catalog)
    assert result.song_id == "picked"
    assert result.identify_status == "auto_matched"


# ---------------------------------------------------------------------------
# 가사 역조회 — 제목이 통째로 틀려도 "이미 있는 곡"을 찾아낸다


def _lyr(song_id, title, artist, lyrics, status="published"):
    return identify_module.LyricsEntry(
        song_id=song_id, title=title, artist=artist, status=status, lyrics=lyrics
    )


def test_normalize_lyrics_strips_lrc_tags():
    """카탈로그 가사는 LRC(`[00:02.21] ...`)로 들어와 있어 태그를 걷어내야 비교가 된다."""
    assert identify_module.normalize_lyrics("[ar:녹황색사회]\n[00:02.21] メラメラとたぎれ") == "メラメラとたぎれ"


def test_normalize_lyrics_ignores_spacing_and_punctuation():
    """Whisper 전사는 띄어쓰기·구두점이 제멋대로다 — 둘을 같은 평면에 올린다."""
    assert identify_module.normalize_lyrics("나만, 봄!") == identify_module.normalize_lyrics("나만 봄")


def test_find_lyrics_matches_finds_song_despite_wrong_title():
    """실제 사고(perf #1370) 재현 — 제목 추측은 `メランコリック`이었지만 가사는 `Mela!`다.

    제목 기반 shortlist에는 정답이 들어가지도 않으므로 가사 대 가사로 직접 훑어야 잡힌다.
    """
    catalog = [
        _lyr(
            "mela", "Mela!", "녹황색사회",
            "[00:02.21] メラメラとたぎれ\n[00:07.37] こんな僕も君のヒーローになりたいのさ",
        ),
        _lyr("other", "좋아하니까.", "유이카", "[00:01.00] きみのことが すきだから"),
    ]
    hits = identify_module.find_lyrics_matches(
        "君が僕のヒーローだったように 今なんじゃない? メラメラとたぎれ", catalog
    )
    assert hits, "가사가 겹치는데 후보가 비면 가드가 무력하다"
    assert hits[0][1].song_id == "mela"


def test_find_lyrics_matches_ignores_unrelated_songs():
    """겹치지 않는 가사는 임계값에 못 미쳐 걸리지 않는다 — 매번 걸리면 가드가 무시된다."""
    catalog = [_lyr("other", "좋아하니까.", "유이카", "きみのことが すきだから ずっと")]
    assert identify_module.find_lyrics_matches("모두 잠드는 밤에 혼자 우두커니 앉아", catalog) == []


def test_find_lyrics_matches_empty_inputs():
    """빈 가사·빈 카탈로그는 예외 없이 빈 결과 — 호출부가 '확인 불가'를 스스로 다룬다."""
    assert identify_module.find_lyrics_matches("", [_lyr("a", "t", "x", "가사")]) == []
    assert identify_module.find_lyrics_matches("가사", []) == []
    assert identify_module.find_lyrics_matches("가사", [_lyr("a", "t", "x", "   ")]) == []


def _cat(song_id, title, artist=None):
    return identify_module.CatalogEntry(song_id=song_id, title=title, artist=artist)


def test_normalize_title_key_drops_credits_and_spacing():
    """괄호 크레딧·띄어쓰기·문장부호가 달라도 같은 곡은 같은 키 — 실제 중복 사례들."""
    key = identify_module.normalize_title_key
    assert key("휘파람 (블랙핑크)") == key("휘파람")
    assert key("홀로 아리랑") == key("홀로아리랑")
    assert key("좋아해 (윤하)") == key("좋아해")
    assert key("Eternal Snow ( 달빛천사 OST )") == key("eternal snow")
    assert key("휘파람") != key("휘파람 소리")


def test_normalize_title_key_keeps_bracket_only_title():
    """괄호뿐인 제목이 빈 키가 되면 모든 곡과 '같은 제목'이 돼 버린다."""
    assert identify_module.normalize_title_key("(여자)아이들") != ""
    assert identify_module.normalize_title_key("[ ]") == ""


def test_find_same_title_reproduces_whistle_duplicate():
    """2026-12 사고 재현 — 노래책의 `휘파람/선우정아`가 있으면 `휘파람` 신곡 등록이 걸려야 한다."""
    catalog = [_cat("sw", "휘파람", "선우정아"), _cat("x", "휘파람 소리", "누군가")]
    hits = identify_module.find_same_title("휘파람", catalog)
    assert [e.song_id for e in hits] == ["sw"]


def test_find_same_title_empty():
    assert identify_module.find_same_title("", [_cat("a", "휘파람")]) == []
    assert identify_module.find_same_title("새 노래", [_cat("a", "휘파람")]) == []
