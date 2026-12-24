"""update_blog.py 회귀 테스트. 실행: python -m unittest discover -s tests -v (저장소 루트에서)"""
import io
import os
import re
import subprocess
import sys
import contextlib
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))
import update_blog  # noqa: E402

RSS = '''<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>wontellij.log</title><link>https://velog.io/@wontellij</link>
<description>blog</description>{items}</channel></rss>'''
ITEM = '''<item><title>{title}</title><link>https://velog.io/@wontellij/x</link>
<description><![CDATA[{body}]]></description><pubDate>Mon, 21 Dec 2026 03:00:00 GMT</pubDate></item>'''
HTML_503 = b'<html><head><title>503 Service Temporarily Unavailable</title></head><body></body></html>'


def rss(*items):
    return RSS.format(items=''.join(ITEM.format(title=t, body=b) for t, b in items)).encode('utf-8')


class FakeResponse(io.BytesIO):
    status = 200


def fake_urlopen(responses):
    """responses: 각 호출마다 반환할 bytes 또는 일으킬 예외."""
    calls = []

    def urlopen(request, timeout):
        calls.append((request.full_url, request.get_header('User-agent'), timeout))
        item = responses[min(len(calls), len(responses)) - 1]
        if isinstance(item, Exception):
            raise item
        return FakeResponse(item)
    urlopen.calls = calls
    return urlopen


def http_error(code, retry_after=None):
    headers = {'Retry-After': retry_after} if retry_after else {}
    return urllib.error.HTTPError('https://api.velog.io/rss/@wontellij', code, 'err', headers, io.BytesIO(HTML_503))


def statuses(summary):
    """Job Summary에 찍힌 상태 목록. 한 실행은 정확히 한 상태만 남겨야 한다."""
    return re.findall(r'\*\*Status:\*\* `([A-Z_]+)`', summary)


def git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True,
                          text=True, encoding='utf-8').stdout.strip()


class FetchRetryTest(unittest.TestCase):
    def test_503_then_success_retries_with_backoff(self):  # 시나리오 1
        sleeps = []
        urlopen = fake_urlopen([http_error(503), rss(('글', '본문'))])
        body = update_blog.fetch_feed_bytes(update_blog.rss_url, sleep=sleeps.append, urlopen=urlopen)
        self.assertIn(b'<rss', body)
        self.assertEqual(len(urlopen.calls), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(2 <= sleeps[0] <= 3)
        self.assertEqual(urlopen.calls[0][2], update_blog.REQUEST_TIMEOUT)
        self.assertIn('jw-velog-sync', urlopen.calls[0][1])

    def test_persistent_503_fails_after_all_attempts(self):  # 시나리오 2
        sleeps = []
        urlopen = fake_urlopen([http_error(503)])
        with self.assertRaisesRegex(update_blog.FeedError, r'after 5 attempt\(s\): HTTP 503'):
            update_blog.fetch_feed_bytes(update_blog.rss_url, sleep=sleeps.append, urlopen=urlopen)
        self.assertEqual(len(urlopen.calls), 5)
        self.assertEqual([int(s) for s in sleeps], [2, 4, 8, 16])

    def test_persistent_503_is_classified_unavailable(self):
        urlopen = fake_urlopen([http_error(503)])
        with self.assertRaises(update_blog.FeedUnavailable):
            update_blog.fetch_feed_bytes(update_blog.rss_url, sleep=lambda s: None, urlopen=urlopen)
        self.assertEqual(len(urlopen.calls), 5)

    def test_other_failures_are_not_unavailable(self):
        cases = {
            '404': [http_error(404)],
            '503 then 404': [http_error(503), http_error(503), http_error(404)],
            'persistent 502': [http_error(502)],
            '503 then network error': [http_error(503)] * 4 + [urllib.error.URLError('timed out')],
        }
        for name, responses in cases.items():
            with self.subTest(name):
                with self.assertRaises(update_blog.FeedError) as caught:
                    update_blog.fetch_feed_bytes(update_blog.rss_url, sleep=lambda s: None,
                                                 urlopen=fake_urlopen(responses))
                self.assertNotIsInstance(caught.exception, update_blog.FeedUnavailable)

    def test_404_is_not_retried(self):
        urlopen = fake_urlopen([http_error(404)])
        with self.assertRaisesRegex(update_blog.FeedError, 'HTTP 404'):
            update_blog.fetch_feed_bytes(update_blog.rss_url, sleep=lambda s: None, urlopen=urlopen)
        self.assertEqual(len(urlopen.calls), 1)

    def test_429_honours_retry_after_and_network_errors_retry(self):
        sleeps = []
        urlopen = fake_urlopen([http_error(429, '7'), urllib.error.URLError('timed out'), rss()])
        update_blog.fetch_feed_bytes(update_blog.rss_url, sleep=sleeps.append, urlopen=urlopen)
        self.assertEqual(sleeps[0], 7)
        self.assertEqual(len(urlopen.calls), 3)


class ValidateTest(unittest.TestCase):
    def test_malformed_xml_with_http_200_is_rejected(self):  # 시나리오 3
        broken = rss(('글', '본문'))[:-40]  # 잘린 응답
        with self.assertRaisesRegex(update_blog.FeedError, 'malformed'):
            update_blog.parse_and_validate(broken)

    def test_html_error_page_is_rejected(self):  # 시나리오 3
        with self.assertRaises(update_blog.FeedError):
            update_blog.parse_and_validate(HTML_503)

    def test_valid_empty_feed_vs_abnormal_responses(self):  # 시나리오 4
        self.assertEqual(update_blog.parse_and_validate(rss()), [])
        for bad in (b'', b'   ', b'<rss version="2.0"></rss>', rss(('글', ''))):
            with self.subTest(bad=bad[:40]):
                with self.assertRaises(update_blog.FeedError):
                    update_blog.parse_and_validate(bad)


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.remote = os.path.join(root, 'remote.git')
        self.work = os.path.join(root, 'work')
        git(root, 'init', '-q', '--bare', '-b', 'main', self.remote)
        git(root, 'clone', '-q', self.remote, self.work)
        git(self.work, 'config', 'user.name', 'test')
        git(self.work, 'config', 'user.email', 'test@example.com')
        os.makedirs(os.path.join(self.work, 'velog-posts'))
        self.existing = os.path.join(self.work, 'velog-posts', '기존 글.md')
        with open(self.existing, 'w', encoding='utf-8') as f:
            f.write('기존 본문')
        git(self.work, 'add', '.')
        git(self.work, 'commit', '-q', '-m', 'init')
        git(self.work, 'push', '-q', '-u', 'origin', 'main')
        self.head = git(self.work, 'rev-parse', 'HEAD')

    def tearDown(self):
        import git as gitpython
        gitpython.Repo(self.work).close()
        self.tmp.cleanup()

    def run_main(self, fetch):
        return update_blog.main(fetch=fetch, repo_dir=self.work)

    def run_main_in_actions(self, fetch):
        """GITHUB_STEP_SUMMARY를 임시 파일로 두고 실행해 (종료 코드, stdout, Job Summary)를 돌려준다."""
        summary = os.path.join(self.tmp.name, 'summary.md')
        open(summary, 'w', encoding='utf-8').close()
        out = io.StringIO()
        with mock.patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': summary}), contextlib.redirect_stdout(out):
            code = self.run_main(fetch)
        with open(summary, encoding='utf-8') as f:
            return code, out.getvalue(), f.read()

    @staticmethod
    def http_fetch(responses):
        """실제 fetch_feed_bytes(재시도 포함)를 가짜 urlopen으로 돌린다."""
        urlopen = fake_urlopen(responses)
        fetch = lambda url: update_blog.fetch_feed_bytes(url, sleep=lambda s: None, urlopen=urlopen)
        fetch.calls = urlopen.calls
        return fetch

    def test_persistent_503_is_skipped_without_touching_repo(self):
        fetch = self.http_fetch([http_error(503)])
        code, out, summary = self.run_main_in_actions(fetch)
        self.assertEqual(code, 0)  # Actions 실패(=실패 메일)로 끝나지 않는다
        self.assertEqual(len(fetch.calls), 5)
        self.assertIn('::warning title=Velog sync SKIPPED::Velog RSS unavailable (HTTP 503) - Update skipped', out)
        self.assertEqual(statuses(summary), ['SKIPPED'])
        self.assertIn('Velog RSS unavailable (HTTP 503) - Update skipped', summary)
        self.assertNotIn('UPDATED', summary)
        self.assert_untouched()

    def test_404_and_bad_xml_still_fail(self):
        cases = {
            '404': self.http_fetch([http_error(404)]),
            'malformed xml': lambda url: rss(('글', '본문'))[:-40],
            'html page with 200': lambda url: HTML_503,
            'entry without body': lambda url: rss(('기존 글', '')),
        }
        for name, fetch in cases.items():
            with self.subTest(name):
                code, out, summary = self.run_main_in_actions(fetch)
                self.assertEqual(code, 1)
                self.assertEqual(statuses(summary), ['FAILED'])
                self.assertNotIn('SKIPPED', out)
                self.assert_untouched()

    def test_git_push_error_still_fails(self):
        git(self.work, 'remote', 'set-url', 'origin', os.path.join(self.tmp.name, 'missing.git'))
        import git as gitpython
        with self.assertRaises(gitpython.GitCommandError):
            self.run_main_in_actions(lambda url: rss(('새 글', '본문')))
        with open(os.path.join(self.tmp.name, 'summary.md'), encoding='utf-8') as f:
            self.assertEqual(statuses(f.read()), ['FAILED'])

    def test_normal_update_summary_is_distinct_from_skip(self):
        code, out, summary = self.run_main_in_actions(lambda url: rss(('새 글', '본문')))
        self.assertEqual(code, 0)
        self.assertEqual(statuses(summary), ['UPDATED'])
        self.assertNotIn('SKIPPED', out + summary)
        self.assertNotIn('::warning', out)
        self.assertEqual(git(self.remote, 'rev-parse', 'main'), git(self.work, 'rev-parse', 'HEAD'))
        self.assertNotEqual(git(self.work, 'rev-parse', 'HEAD'), self.head)

    def assert_untouched(self):
        with open(self.existing, encoding='utf-8') as f:
            self.assertEqual(f.read(), '기존 본문')
        self.assertEqual(os.listdir(os.path.join(self.work, 'velog-posts')), ['기존 글.md'])
        self.assertEqual(git(self.work, 'rev-parse', 'HEAD'), self.head)
        self.assertEqual(git(self.remote, 'rev-parse', 'main'), self.head)
        self.assertEqual(git(self.work, 'status', '--porcelain'), '')

    def test_fetch_failure_preserves_files_and_does_not_push(self):  # 시나리오 5
        def failing(url):
            raise update_blog.FeedError('HTTP 503')
        self.assertEqual(self.run_main(failing), 1)
        self.assert_untouched()

    def test_malformed_and_empty_responses_preserve_files(self):  # 시나리오 4·5
        self.assertEqual(self.run_main(lambda url: HTML_503), 1)
        self.assert_untouched()
        self.assertEqual(self.run_main(lambda url: rss(('기존 글', ''))), 1)
        self.assert_untouched()
        self.assertEqual(self.run_main(lambda url: rss()), 0)  # 정상 빈 피드: 변경·push 없음
        self.assert_untouched()

    def test_normal_feed_writes_commits_and_pushes(self):  # 시나리오 6
        feed = rss(('기존 글', '수정된 본문'), ('새: 글?', '새 본문'), ('그대로', 'x'))
        self.assertEqual(self.run_main(lambda url: feed), 0)
        posts = os.path.join(self.work, 'velog-posts')
        with open(os.path.join(posts, '기존 글.md'), encoding='utf-8') as f:
            self.assertEqual(f.read(), '수정된 본문')
        with open(os.path.join(posts, '새 글.md'), encoding='utf-8') as f:
            self.assertEqual(f.read(), '새 본문')
        log = git(self.work, 'log', '--format=%s|%aI', '-3')
        self.assertIn('Update post: 기존 글|', log)
        self.assertIn('Add post: 새: 글?|2026-12-21T12:00:00+09:00', log)  # 새 글은 pubDate(KST)로 커밋
        self.assertEqual(git(self.remote, 'rev-parse', 'main'), git(self.work, 'rev-parse', 'HEAD'))
        # 같은 피드로 다시 돌면 새 커밋이 없어야 한다
        head = git(self.work, 'rev-parse', 'HEAD')
        self.assertEqual(self.run_main(lambda url: feed), 0)
        self.assertEqual(git(self.work, 'rev-parse', 'HEAD'), head)

    def test_same_feed_again_is_no_changes_without_commit_or_push(self):
        feed = lambda url: rss(('기존 글', '수정된 본문'), ('새 글', '새 본문'))
        code, _, summary = self.run_main_in_actions(feed)
        self.assertEqual((code, statuses(summary)), (0, ['UPDATED']))
        head = git(self.work, 'rev-parse', 'HEAD')
        # 원격을 없는 경로로 바꿔 두면, push를 시도하는 순간 실패한다 → 성공하면 push가 없었다는 뜻
        git(self.work, 'remote', 'set-url', 'origin', os.path.join(self.tmp.name, 'missing.git'))
        code, _, summary = self.run_main_in_actions(feed)
        self.assertEqual((code, statuses(summary)), (0, ['NO_CHANGES']))
        self.assertEqual(git(self.work, 'rev-parse', 'HEAD'), head)
        self.assertEqual(git(self.remote, 'rev-parse', 'main'), head)
        self.assertEqual(git(self.work, 'status', '--porcelain'), '')

    def test_feed_matching_existing_files_is_no_changes(self):
        git(self.work, 'remote', 'set-url', 'origin', os.path.join(self.tmp.name, 'missing.git'))
        code, out, summary = self.run_main_in_actions(lambda url: rss(('기존 글', '기존 본문')))
        self.assertEqual((code, statuses(summary)), (0, ['NO_CHANGES']))
        self.assertIn('0 commit(s) created', out)
        self.assertNotIn('::warning', out)
        self.assert_untouched_except_remote_url()

    def test_valid_empty_feed_is_no_changes(self):
        code, _, summary = self.run_main_in_actions(lambda url: rss())
        self.assertEqual((code, statuses(summary)), (0, ['NO_CHANGES']))
        self.assert_untouched()

    def assert_untouched_except_remote_url(self):
        with open(self.existing, encoding='utf-8') as f:
            self.assertEqual(f.read(), '기존 본문')
        self.assertEqual(git(self.work, 'rev-parse', 'HEAD'), self.head)
        self.assertEqual(git(self.remote, 'rev-parse', 'main'), self.head)
        self.assertEqual(git(self.work, 'status', '--porcelain'), '')


if __name__ == '__main__':
    unittest.main()
