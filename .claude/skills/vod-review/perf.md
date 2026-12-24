# 단계: perf — performance 구간 재전사로 검증·보강

이미 기록된 `performances`(daily 자동매칭 또는 ingest가 만든 것)를 **로컬에서 검증·보강**한다.
각 곡을 재전사해 ①진짜 노래인지 ②BJ가 혼자 불렀는지 ③**곡 끝(end_s)** 을 채우고, 구간 가사(전사문)·
제목·`song_id`를 채운 뒤 `local_review`를 기록한다.

**핵심 — start는 진실, end는 여기서 정한다(North Star).** 댓글 타임라인 곡은 daily가 `start_s`(팬
댓글 시각, 신뢰)만 넣고 **`end_s = start_s`(0길이 센티넬 = "end 미정")** 로 둔다. 그래서 이 단계의
주 임무는 **곡이 끝나는 시각을 찾아 `end_s`를 채우는 것**이다 — start는 댓글값이면 **건드리지 않는다**.
(ingest 곡은 사람이 이미 end>start를 넣었으니, 그 경계를 확인·트림만 한다.) end가 채워져 verified가
되기 전엔 `plan_songs`가 0길이를 드롭해 영상 빌드 대상이 아니다(pull 방식).

## 두 축 — local_review로 일하고, needs_review는 사람 escalation으로만
- **`local_review`** (이 단계의 작업 기준): `pending`(미검토) → `verified`(로컬 검토 완료).
  이 단계는 `pending`을 돌며 검토하고, **끝나면 항상 `verified`로** 만든다(=검토했다는 사실).
- **`identify_status`** (식별 + escalation): `auto_matched`(해결·연결됨) / `confirmed`(사람 확정,
  건드리지 않음) / **`needs_review`**(로컬 검토 후에도 사람이 봐야 할 소수 — 애매/식별불가).
  needs_review는 기본값이 아니라 검토하고도 남는 소수에만 붙이는 escalation 플래그다.

## 사전 준비
`.env`에 `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `GROQ_API_KEY`(+`_2`/`_3` 선택).
**전사 명령은 `PATH`에 `.venv/bin`을 넣어 실행한다** — `transcribe`가 `yt-dlp`를 subprocess로
부르는데 이 repo는 `yt-dlp`를 `.venv/bin`에만 두므로, `PATH`를 안 맞추면 `FileNotFoundError`로
**조용히 빈 전사**가 나온다(에러 안 뜸). 프리앰블: `set -a; source .env; set +a; export PATH="$PWD/.venv/bin:$PATH"`.

## 실행 순서

1. **대상 목록.** (라우터가 이미 받았으면 재사용.)
   ```bash
   set -a; source .env; set +a; .venv/bin/python -m soopts perfs --local pending --json
   ```
   각 항목: `id, title_no, start_s, end_s, title_guess, song_id, identify_status, local_review, has_lyrics`.

   **구독자 전용 VOD는 자동 스킵 — 전사를 시도하지도, 사용자에게 묻지도 않는다.** 제목에 `구플뱅`이
   있는 VOD(worklist의 title_no를 `vods --status analyzed,done --json`의 제목과 대조)는 대상에서 뺀다.
   계정 없이는 yt-dlp가 m3u8을 못 받아 전사·영상 빌드가 모두 불가능하다. 제목에 표시가 없어도
   전사가 `SubscriberOnlyError: 구독자 전용 VOD…`로 끝나면 그 VOD의 나머지 곡도 바로 건너뛴다.
   performance는 **pending 그대로 둔다**(삭제·클립금지 등재·needs_review 전환 없음 — 딥링크는 start만으로
   작동하고, end가 센티넬이라 youtube 게이트가 알아서 막는다). 결과 보고에는 `구독자 전용 J곡 — 스킵`
   한 줄만 남긴다.

   **멀티파트 VOD는 전사 전에 offset 정합성을 VOD당 한 번 확인한다** — SOOP이 앞 파트 duration을
   잘못 보고하면 뒤 파트 곡들이 **엉뚱한 오디오로 전사돼 end_s가 통째로 틀어진다**(딥링크는 맞는데
   오디오만 다른 상황):
   ```bash
   set -a; source .env; set +a; .venv/bin/python -m soopts verify-parts <title_no>
   ```
   `⚠️ 뒤 파트 offset 오염`이 뜨면 그 VOD의 전사를 신뢰하지 말고 보류(`needs_review`)하고 사람에게
   알린다. `✓ 일치` 또는 단일 파트면 그대로 진행.

2. **곡 구간 전사 — start부터 앞으로 넉넉히.** 댓글 곡은 `end_s`가 센티넬(=start)이라 `--end`에
   그대로 쓰면 0길이라 빈 전사가 된다. **start부터 넉넉한 창**(예: `start + 420`, 긴 곡이면 더)을
   `--segments`로 전사한다. 창은 **BJ의 종료 멘트("땡큐/(곡명)였습니다")가 보일 만큼** 잡아야 한다
   — 안 보이면 곡이 아직 안 끝난 것이니 `--end`를 늘려 다시 전사한다. worklist에서 **다음 행(다음 곡)
   의 start**가 자연스러운 상한이다. (제목이 영어권이면 `--lang en`.)
   ```bash
   set -a; source .env; set +a; \
     .venv/bin/python -m soopts transcribe <title_no> --start <start_s> --end $((<start_s> + 420)) --segments \
     --save work/<title_no>/segs/<perf_id>.json
   ```
   `--save`는 같은 세그먼트를 파일로도 남긴다 — ③의 식별과 ④의 적용이 `--lyrics-from`으로 여기서 곡 구간
   가사를 꺼내므로 **가사를 손으로 옮겨 쓰지 않는다**(아래 규칙 ⚠️ 참조).
   `--segments`는 `[{start,end,text}]`(VOD 절대초)를 출력한다 — **종료 멘트 위치를 찾아 그 앞의
   마지막 가사를 종료로 잡는 용도**(③ 참조). (ingest 곡은 이미 end>start가 있으니 그 구간을 전사해 확인만.)

3. **Claude 검증 3종 + 식별.** 전사문을 읽고(공유 판정 규칙 SKILL.md 참조):
   - **① 진짜 노래?** 흐르는 가사가 이어짐(게임 대화·BGM·잡담 아님).
   - **② BJ 솔로?** 단일 목소리·라이브 느낌(합창·게스트·크루·스튜디오 음질=튼 것 아님). 애매하면 needs_human.
   - **③ 곡 끝(end_s) 채우기? — "종료 리추얼 앵커 + 아웃트로 포함".** 이 BJ는 곡이 끝나면
     **거의 항상** 종료 멘트를 한다: **"땡큐/띵큐/빙큐/띵교" → "(곡명)였습니다/이었습니다"**(또는
     "오늘의 방종곡/오프닝 …"). **앵커는 "(곡명)였습니다" 선언이 시작되는 지점**으로 잡고, 그게
     안 보이면 첫 "땡큐/띵큐"로 잡는다 — 앞의 "땡큐"가 길게 늘어지면(아웃트로가 깔린 채) 그 시작이
     아니라 **선언 시작**이 정답에 가깝다(실측: 만약에는 땡큐 시작 8224가 아니라 선언 8240이 정답).
     마지막 가사와 이 지점 사이의 공백은 **반주 아웃트로이므로 포함**한다 — Whisper는 반주를 안
     받아써서 **"마지막 가사"에서 자르면 아웃트로가 통째로 날아간다**(실측 정답: 기다리다는 마지막
     가사 **+19s**, 오늘 헤어졌어요 **+14s**).
     - **⚠️ 반주가 종료 멘트 "밑에" 깔린다 — 선언 시작이 아니라 반주가 끝나는 지점까지.**
       Whisper는 **말만** 받아쓰고 그 밑에 흐르는 **반주는 안 보여준다.** BJ가 "(곡명)이었습니다"를
       외치는 동안에도 반주 아웃트로가 몇~십수 초 더 흐르다 끝나는 곡이 많다(실측: 가짜 아이돌은
       선언 텍스트 14816이 아니라 반주가 끝나는 14830이 정답, +14s). 그래서 **선언 시작은 하한**일
       뿐이고, 실제 끝은 대개 그보다 뒤다. **특히 "트림"(end를 줄이는) 판단을 조심하라** — 안 보이는
       반주를 자를 위험이 크다. 애매하면 **늘리는 쪽/옛값 유지**, 정확한 페이드는 사람 귀로.
     - **⚠️ Guard A(중간 절단 금지):** 종료 멘트 전에 **가사가 다시 나오면** 곡이 안 끝난 것 —
       조용한 브릿지·간주에서 멈추지 말고 계속 읽어라. (사고: 사건의 지평선 end_s가 마지막
       "사건의 지평선 너머로" 후렴 직전에 찍혀 −81s, 들리나요 조용한 브릿지 직후 −43s.)
     - **⚠️ Guard B(과다 포함 금지):** 마지막 가사와 종료 멘트 사이가 **별풍선 감사·게임 잡담 등
       명백한 딴 얘기**로 길게(대략 >15s) 채워져 있으면 그건 아웃트로가 아니다 → 마지막 가사
       직후로 잡아라. (사고: 벽지무늬는 마지막 가사 직후 40s 별풍선 감사 뒤에 "땡큐"가 나와,
       그걸 종료로 잡으면 +48s 오염.) **아웃트로(반주 공백)와 잡담(딴 얘기)은 tail을 읽어 구분.**
     - 종료 멘트가 창 안에 안 보이면 곡이 아직 안 끝난 것 → `--end`를 늘려 재전사(2번).
     - 빌드가 `outro_tail_s`(기본 7s)를 더 붙이므로 end_s는 종료 멘트 시작이면 충분(초 단위로
       음악 끝음까지 안 맞춰도 된다). **start는 댓글값이라 건드리지 않고(신뢰), end만 정한다.**
     (ingest 곡은 사람이 넣은 end가 길면 트림, 시작이 명백히 틀렸으면 그때만 start도 보정.)
   - **④ 클립금지 발화가 있나?** 곡 끝 종료 멘트 **뒤쪽**을 같이 읽는다. BJ가 "클립 금지",
     "아무데도 올리지 마세요" 같은 말을 하면 그 곡(또는 그날 방송 전체)은 유튜브 합본에
     넣으면 안 된다. 팬 타임라인의 `[클립금지]` 태그와 **독립된 축**이라 태그가 없어도 나온다
     (실측: `205491275` 15872s에서 그날 곡 **전체**를 금지 — 팬 태그는 없었다).
     발견하면 **사용자에게 알리고 승인받아** `clip_bans.toml`에 등재한다(사유 + 근거 인용 필수,
     `[[vod]]`=방송 전체 / `[[song]]`=곡 하나). 등재하면 `soopts clip-bans`에 보인다.
     **⚠️ 등재는 `develop`에 머지될 때 비로소 효력이 생긴다 — 승인받은 그 턴에 커밋→PR→머지까지
     끝낸다.** `youtube.yml`은 `actions/checkout@v4`(ref 미지정)라 스케줄 실행이 **default
     브랜치(`develop`)의 장부**를 읽고 하루 2회 돈다. 파일만 고쳐 두면 아무것도 막지 않은 상태이고,
     대상 VOD의 `youtube_status`가 NULL이면 다음 스케줄이 그대로 올려버린다 — 업로드는 삭제·수정
     API가 없어 되돌릴 수 없다. 실측 사고(2026-09-27→10-06): perf 2652(수란x크러쉬 Love Story)·
     2633(송소희 Not a Dream)을 작성만 하고 커밋하지 않은 9일 사이에 두 VOD가 업로드돼
     `youtu.be/8NqvUc2v0_Q?t=0`(합본 **첫 챕터**)·`youtu.be/NBjkbelXNZA?t=2660`로 박혔다.
     **`[수출금지]`도 `[클립금지]`와 같은 뜻**으로 보고 등재한다(사용자 확정 2026-10-06).
     **막히는 범위가 둘이 다르다(2026-09-16, PR #93):** `[[song]]`은 **그 곡만** 합본에서 빠지고
     VOD는 그대로 업로드된다(남는 곡이 0개면 그때만 VOD가 막힌다). `[[vod]]`는 방송 전체가 막힌다.
     그러니 곡 하나를 등재하면서 "이 VOD는 업로드 불가"라고 보고하지 말 것.
     **`performances`는 그대로 둔다** — 막는 건 영상뿐이고 딥링크(타임스탬프)는 계속 제공한다.
     `identify_status`/`youtube_status`를 빌려 막던 예전 방식은 쓰지 않는다(사유가 안 남아
     나중에 구분이 안 된다).
   - **식별:** 가사로 제목/가수를 정하고 카탈로그 매칭 확인:
     ```bash
     set -a; source .env; set +a; .venv/bin/python -m soopts match-song --title "<제목>" --artist "<가수>" --lyrics-from work/<title_no>/segs/<perf_id>.json --start-s <start_s> --end-s <end_s>
     ```
     - `song_id` 나옴 → 카탈로그에 있음.
     - `song_id: null` → 신곡. **실제로 없을 때만** draft 등록(match-song으로 먼저 확인, 중복 방지):
       ```bash
       set -a; source .env; set +a; .venv/bin/python -m soopts add-song --title "<제목>" --artist "<가수>" --lyrics-from work/<title_no>/segs/<perf_id>.json --start-s <start_s> --end-s <end_s>
       # 출력된 uuid가 song_id
       ```
   - **⚠️ song_id가 이미 있어도(auto_matched) 믿지 말고 교차검증하라.** 연결된
     `songs.title`/`artist`가 **방금 전사한 가사와 실제로 일치하는지** 확인한다 — 기존 링크가
     엉뚱한 곡을 가리켜도 "식별됨"처럼 보인다. 불일치면 `match-song`으로 재식별해 song_id를
     재연결(또는 draft). 이 라벨은 유튜브 오버레이가 **영상 픽셀에 구워져** 사후 수정이 재업로드
     밖에 없으므로(업로드 예정 VOD는 특히) 제목 정확성을 최우선으로 검증한다.
     - **⭐ 댓글(팬이 적은 `🎤 아티스트 - 제목`)이 항상 우선 — 사람이 손수 적은 것이라 가장 신뢰.**
       팬이 `🎤 뷰렛 - Dreams Come True`라 적었으면 **가수는 뷰렛**이다(원곡이 S.E.S.여도). 카탈로그에
       그 가수 버전이 없어 원곡자(S.E.S.)로 auto_match됐으면 **오식별로 보고** `add-song`으로 팬이 적은
       가수의 draft를 만들어(`add-song --new-version`) `set-perf --song-id`로 재연결한다. 즉 커버라도
       **팬 크레딧을 따른다**(예전엔 원곡자 유지였으나 "댓글 우선"으로 뒤집힘).
     - **⭐ 팬 크레딧이 없으면(로컬 ingest VOD·타임라인 없는 곡) 노래책에 이미 있는 같은 제목 행이 정답이다.**
       그 행이 곧 이 BJ가 부르는 버전이다. 가사로 곡을 알아봤다고 **원곡 가수로 draft를 만들지 마라** —
       커버는 가사가 같아 가사 가드가 기존 행을 띄우는데, 그걸 "다른 가수의 커버"로 보고 넘기면 중복이
       생긴다. 실측 사고(2026-10 생성, 2026-12 발견): 노래책 `휘파람/선우정아`를 두고 `휘파람/블랙핑크`
       draft가 생겨 타임라인 없는 VOD 2개(169206001·169234007)가 그쪽에 붙은 채 업로드됐다 — 팬이 적은
       VOD 3개는 모두 `선우정아ver`였다. 같은 제목 행이 여러 개면(동명이곡·버전별 행) **같은 제목의 다른
       performance에 팬이 적은 크레딧**을 보고 이 BJ가 부르는 쪽을 고른다. 그래도 못 고르면 `needs_review`.
     - **`add-song`은 같은 제목이 있으면 거절한다(`--force`로도 안 넘어간다).** 괄호 크레딧·띄어쓰기·
       문장부호를 뺀 제목이 같은 행을 보여 주고 멈춘다. 새 행은 **팬이 다른 가수를 직접 적은 커버**거나
       **가사가 다른 진짜 동명이곡**일 때만 `--new-version`으로 만든다. 팬 크레딧 없이 `--new-version`을
       쓰지 마라. (`--force`는 여전히 가사 가드만 넘긴다 — 두 가드는 따로다.)
     - **곡명 vs OST명 혼동 주의:** 곡명과 OST명이 겹치면 헷갈리기 쉽다(예: `오렌지`는
       *4월은 너의 거짓말* OST라 "거짓말"로 오인 금지). 팬 크레딧 + 가사로 판단.

4. **적용(set-perf).** 검토했으면 **항상 `--local-review verified`**, `identify-status`는 결과에 따라:
   ```bash
   set -a; source .env; set +a; .venv/bin/python -m soopts set-perf <id> \
     --lyrics-from work/<title_no>/segs/<perf_id>.json --title-guess "<제목>" --song-id <song_id> \
     --identify-status auto_matched --local-review verified \
     --start-s <보정시작> --end-s <보정끝>
   ```
   - **확실히 해결**(진짜 노래 + BJ + 시간 OK + 식별/draft 연결) → `--identify-status auto_matched --local-review verified` (+ song_id).
   - **로컬 검토했지만 사람이 봐야 함**(노래 아님 의심 / BJ 불확실 / 끝내 식별 불가) →
     `--identify-status needs_review --local-review verified`.
   - **바꿀 필드만 보낸다**(안 보낸 필드는 유지). 이미 `confirmed`인 건 건드리지 않는다.

## 규칙 (공유 규칙에 더해)
- **전사문을 실제로 읽고 판정하라** — title_guess만 믿지 말 것(그게 틀렸을 수 있어 재검증하는 것).
- **⚠️ 가사를 직접 쓰지 마라 — 응답이 출력 필터에 막혀 작업이 중단된다.** `--lyrics "<가사>"`처럼 가사를
  인자로 타이핑하거나 보고에 가사 소절을 인용하면 저작권 가사를 원문 그대로 출력하게 되고, API의 출력
  콘텐츠 필터가 그 응답을 막는다(2026-09 백필 중 2회 — 둘 다 가사가 든 `set-perf`를 쓰기 직전).
  Whisper 오인식을 공개 가사로 '고쳐' 적는 것도 같은 문제다. 가사는 항상 `transcribe --save` 파일 →
  `--lyrics-from`으로 **코드가** 넣게 하고(저장값은 들린 그대로의 전사문), 판정 근거는
  `17854s "(곡명)였습니다"`처럼 **초 + 비가사 발화**로 적는다.
- **song_id가 연결돼 있어도 그 곡이 맞는지 가사로 확인하라** — auto_matched는 "식별 시도됨"일 뿐
  정답 보장이 아니다. 틀린 song_id가 유튜브 오버레이/설명에 그대로 박히고, 오버레이는 재업로드로만
  고칠 수 있다(삭제/수정 API 없음).
- **검토했으면 `local_review=verified`.** 사람 손이 필요한 경우만 `identify_status=needs_review`로 표시.
- **end_s는 "종료 리추얼 앵커 + 아웃트로 포함"으로 채운다**(③) — 종료 멘트("땡큐/(곡명)였습니다")가
  **시작되는 지점**. 마지막 가사~종료 멘트 사이 반주 아웃트로는 **포함**(Whisper가 반주를 못 받아써서
  마지막 가사에서 자르면 아웃트로가 날아감). 단 그 사이가 별풍선 감사·게임 잡담이면 아웃트로 아님 →
  마지막 가사 직후로(Guard B). 곡 중간 조용한 구간에서 멈추지 말 것(Guard A). 댓글 곡은 센티넬(=start)을
  실제 끝으로 **설정**, ingest 곡은 긴 end를 트림. start는 신뢰(안 건드림). 구간 비정상(<30s)이면 보류.
- **대량 처리 시 진행/결과 요약을 보여준다.** 파괴적 판단(needs_human·경계 보정)은 근거를 남기되 **초 단위 시각 + 비가사 발화**로 적는다(가사 인용 금지 — 위 ⚠️).
- 전사 실패한 곡은 건너뛰고(그대로 pending) 표에 남긴다. 단 구독자 전용(`구플뱅`/`SubscriberOnlyError`)은
  실패가 아니라 정해진 스킵이다 — 표에 곡별로 늘어놓지 말고 개수 한 줄만.
- 처리 후 캐시 정리: `rm -f work/*/clips/seg_*.mp4`, 세그먼트 파일은 `rm -rf work/*/segs`
