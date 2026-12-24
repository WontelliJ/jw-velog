import calendar
import feedparser
import git
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
import xml.sax
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

# 벨로그 RSS 피드 URL
# example : rss_url = 'https://api.velog.io/rss/@rimgosu'
rss_url = 'https://api.velog.io/rss/@wontellij'

# 깃허브 레포지토리 경로
repo_path = '.'

# RSS 요청 설정: 일시 오류(429/5xx, 네트워크 오류)만 지수 백오프로 재시도한다.
REQUEST_TIMEOUT = 20          # 초, 요청 1회당
MAX_ATTEMPTS = 5              # 최초 1회 + 재시도 4회
BACKOFF_BASE = 2              # 2, 4, 8, 16초 (+ 0~1초 지터)
MAX_RETRY_AFTER = 60          # 429 Retry-After 상한(초)
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
USER_AGENT = 'jw-velog-sync/1.0 (+https://github.com/WontelliJ/jw-velog)'


class FeedError(RuntimeError):
    """RSS를 받지 못했거나 믿을 수 없는 응답. 이 오류가 나면 파일·커밋·push를 하지 않는다."""


class FeedUnavailable(FeedError):
    """재시도를 모두 쓴 뒤에도 RSS가 HTTP 503(외부 서비스 장애)인 경우.

    실행을 실패로 끝내지 않고 SKIPPED로 끝낸다. 404·XML 오류·검증 실패·네트워크 오류·
    다른 5xx는 여기에 해당하지 않으며 FeedError로 실패 처리된다.
    """


SKIP_WARNING = 'Velog RSS unavailable (HTTP 503) - Update skipped'


def log(message):
    print(f'[update_blog] {message}', flush=True)


def fetch_feed_bytes(url, *, attempts=MAX_ATTEMPTS, timeout=REQUEST_TIMEOUT,
                     sleep=time.sleep, urlopen=urllib.request.urlopen):
    """RSS 원문(bytes)을 받아 온다. 일시 오류는 재시도하고, 끝까지 실패하면 FeedError."""
    request = urllib.request.Request(url, headers={
        'User-Agent': USER_AGENT,
        'Accept': 'application/rss+xml, application/xml;q=0.9, text/xml;q=0.8',
    })
    last_error = None
    last_status = None
    for attempt in range(1, attempts + 1):
        retry_after = None
        last_status = None
        try:
            with urlopen(request, timeout=timeout) as response:
                status = getattr(response, 'status', 200)
                body = response.read()
            if status == 200:
                if attempt > 1:
                    log(f'RSS fetched on attempt {attempt}/{attempts}')
                return body
            last_error = f'HTTP {status}'
            last_status = status
            if status not in RETRYABLE_STATUS:
                break
        except urllib.error.HTTPError as error:
            last_error = f'HTTP {error.code}'
            last_status = error.code
            if error.code not in RETRYABLE_STATUS:
                break
            header = error.headers.get('Retry-After') if error.headers else None
            if header and header.strip().isdigit():
                retry_after = min(int(header.strip()), MAX_RETRY_AFTER)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as error:
            last_error = f'{type(error).__name__}: {getattr(error, "reason", error)}'

        if attempt < attempts:
            delay = retry_after if retry_after is not None else BACKOFF_BASE ** attempt + random.uniform(0, 1)
            log(f'RSS attempt {attempt}/{attempts} failed ({last_error}); retrying in {delay:.1f}s')
            sleep(delay)

    message = f'Velog RSS request failed after {attempt} attempt(s): {last_error} ({url})'
    if last_status == 503 and attempt == attempts:
        raise FeedUnavailable(message)
    raise FeedError(message)


def parse_and_validate(body):
    """받은 원문이 온전한 RSS인지 확인하고 글 목록을 돌려준다.

    - XML이 깨졌거나 RSS/Atom이 아니면(HTML 오류 페이지 등) FeedError.
    - 형식은 정상인데 글이 0개면 빈 목록(정상 빈 피드). 기존 파일은 지우지 않으므로 안전하다.
    - 글 하나라도 제목·본문이 비어 있으면 불완전한 응답으로 보고 전체를 거부한다.
    """
    feed = feedparser.parse(body)
    # XML 구문 오류(잘린 응답 등)만 실패로 본다. 인코딩·네임스페이스 같은 무해한 bozo 경고는
    # 정상 피드에서도 날 수 있으므로 아래 형식 검사에 맡긴다.
    if feed.bozo and isinstance(feed.get('bozo_exception'), xml.sax.SAXException):
        raise FeedError(f'Velog RSS is malformed: {feed.get("bozo_exception")!r}')
    if not feed.get('version'):
        raise FeedError('Velog RSS response is not an RSS/Atom document')
    if 'title' not in feed.feed:
        raise FeedError('Velog RSS has no channel title; response looks incomplete')

    for index, entry in enumerate(feed.entries):
        title = (entry.get('title') or '').strip()
        description = entry.get('description') or ''
        if not title or not description.strip():
            raise FeedError(f'Velog RSS entry #{index + 1} is missing a title or body; refusing partial update')
        if not re.sub(r'[\\/:*?"<>|]', '', title).strip():
            raise FeedError(f'Velog RSS entry #{index + 1} title has no usable file name: {title!r}')
    return feed.entries


def get_published_kst(entry):
    """글이 처음 벨로그에 올라간 시각(KST)을 ISO 8601 문자열로 반환.
    새 글을 늦게 감지하더라도(예: 자정 직전 발행) 실제 발행 시각 기준으로
    GitHub 잔디에 반영되게 하기 위함. 벨로그 RSS의 pubDate는 글을 수정해도
    갱신되지 않고 최초 발행 시각으로 고정되므로, 기존 글 수정 시에는 이 값을
    쓰지 않고 감지된(=지금) 시각을 그대로 커밋 날짜로 사용해야 한다."""
    struct_time = getattr(entry, 'published_parsed', None) or getattr(entry, 'updated_parsed', None)
    if not struct_time:
        return None
    utc_dt = datetime.fromtimestamp(calendar.timegm(struct_time), tz=timezone.utc)
    return utc_dt.astimezone(KST).isoformat()


def sync_posts(entries, repo, posts_dir):
    """검증된 글 목록을 파일로 저장하고 커밋한다. 만든 커밋 수를 돌려준다."""
    # 'velog-posts' 폴더가 없다면 생성
    if not os.path.exists(posts_dir):
        os.makedirs(posts_dir)

    commits = 0
    # 각 글을 파일로 저장하고 커밋
    for entry in entries:
        # 파일 이름에서 유효하지 않은 문자 제거 (Windows에서 클론 시 깨지지 않도록
        # Windows 파일명 금지 문자 \ / : * ? " < > | 를 전부 제거)
        file_name = re.sub(r'[\\/:*?"<>|]', '', entry.title).strip()
        file_name += '.md'
        file_path = os.path.join(posts_dir, file_name)

        # 새 글이면 생성, 이미 있는 글이면 내용이 바뀐 경우에만 갱신
        is_new = not os.path.exists(file_path)

        existing_content = None
        if not is_new:
            with open(file_path, 'r', encoding='utf-8') as file:
                existing_content = file.read()

        if is_new or existing_content != entry.description:
            with open(file_path, 'w', encoding='utf-8') as file:
                file.write(entry.description)  # 글 내용을 파일에 작성

            # 깃허브 커밋
            repo.git.add(file_path)
            # 새 글이면 실제 발행 시각으로, 기존 글 수정이면 지금 감지한 시각 그대로 커밋한다.
            # (벨로그 RSS의 pubDate는 수정해도 최초 발행 시각에서 안 바뀌기 때문에,
            #  수정 글에 pubDate를 쓰면 오히려 엉뚱한 날짜로 잔디가 찍힌다.)
            commit_message = f'Add post: {entry.title}' if is_new else f'Update post: {entry.title}'
            commit_date = get_published_kst(entry) if is_new else None
            if commit_date:
                with repo.git.custom_environment(GIT_AUTHOR_DATE=commit_date, GIT_COMMITTER_DATE=commit_date):
                    repo.git.commit('-m', commit_message)
            else:
                repo.git.commit('-m', commit_message)
            commits += 1
    return commits


# 실행 결과 상태. Job Summary 제목과 첫 줄에 그대로 찍어 Actions 화면에서 구분되게 한다.
UPDATED = 'UPDATED'          # 새 글 추가·수정으로 실제 커밋이 생겨 push함
NO_CHANGES = 'NO_CHANGES'    # RSS 수집·검증은 정상, 바뀐 글이 없어 커밋·push 없음
SKIPPED = 'SKIPPED'          # 재시도 후에도 HTTP 503(외부 장애): 저장소를 건드리지 않음
FAILED = 'FAILED'            # 그 밖의 오류: 실행을 실패로 끝냄

STATUS_HEADINGS = {
    UPDATED: '✅ Velog sync: UPDATED',
    NO_CHANGES: '➖ Velog sync: NO_CHANGES',
    SKIPPED: '⚠️ Velog sync: SKIPPED',
    FAILED: '❌ Velog sync: FAILED',
}


def write_job_summary(status, body):
    """GitHub Actions Job Summary에 상태를 남긴다. Actions 밖(로컬 실행)에서는 아무것도 하지 않는다."""
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if not path:
        return
    with open(path, 'a', encoding='utf-8') as file:
        file.write(f'## {STATUS_HEADINGS[status]}\n\n**Status:** `{status}`\n\n{body.rstrip()}\n')


def main(fetch=fetch_feed_bytes, repo_dir=repo_path):
    # 1) 수집·검증을 먼저 끝낸다. 실패하면 파일·커밋·push 없이 끝낸다.
    try:
        entries = parse_and_validate(fetch(rss_url))
    except FeedUnavailable as error:
        # 외부 장애(503 지속)는 SKIPPED: 저장소를 열기 전에 끝내므로 파일·HEAD·원격이 바뀌지 않는다.
        print(f'::warning title=Velog sync SKIPPED::{SKIP_WARNING}', flush=True)
        log(f'SKIPPED: {error}')
        log('No files were changed and nothing was pushed.')
        write_job_summary(SKIPPED,
            f'**{SKIP_WARNING}**\n\n'
            '이번 실행은 정상 업데이트가 아닙니다. Velog RSS가 재시도 후에도 HTTP 503(외부 서비스 장애)이라 '
            '수집을 건너뛰었습니다. 파일·커밋·push는 하지 않았고, 다음 예약 실행에서 다시 시도합니다.\n\n'
            f'- 상세: `{error}`')
        return 0
    except FeedError as error:
        log(f'ERROR: {error}')
        log('No files were changed and nothing was pushed.')
        write_job_summary(FAILED, f'RSS 수집·검증 실패. 파일·커밋·push는 하지 않았습니다.\n\n- 상세: `{error}`')
        return 1

    if not entries:
        log('Velog RSS is a valid feed with no entries; nothing to update.')
        write_job_summary(NO_CHANGES, 'RSS 수집·검증 정상. 피드에 글이 없어 커밋·push 없음.')
        return 0

    # 2) 검증된 글만 파일로 반영하고, 실제 커밋이 생긴 경우에만 push
    try:
        repo = git.Repo(repo_dir)
        commits = sync_posts(entries, repo, os.path.join(repo_dir, 'velog-posts'))
        log(f'{len(entries)} entries checked, {commits} commit(s) created.')
        if commits:
            repo.git.push()
    except Exception as error:
        log(f'ERROR: {type(error).__name__}: {error}')
        write_job_summary(FAILED, f'파일 반영·커밋·push 중 오류.\n\n- 상세: `{type(error).__name__}`')
        raise

    if not commits:
        log('No post changed; nothing committed or pushed.')
        write_job_summary(NO_CHANGES, f'RSS 수집·검증 정상. 글 {len(entries)}개 확인, 바뀐 글이 없어 커밋·push 없음.')
        return 0

    write_job_summary(UPDATED, f'RSS 수집·검증 정상. 글 {len(entries)}개 확인, 새 커밋 {commits}개, push 완료.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
