#!/usr/bin/env python3
"""
Rolodex browser smoke tests.
Drives the web UI through its user journeys with Playwright, and fails on any uncaught page
error, console error or Content-Security-Policy violation a journey does not expect.

Usage:
    python3 tests/browser_smoke.py            # against localhost:5000
    BASE_URL=http://myhost:8080 python3 tests/browser_smoke.py

Needs: pip install -r tests/requirements-browser.txt && python3 -m playwright install chromium
    ROLODEX_REQUIRE_BROWSER=1              fail instead of skipping without Playwright (CI sets it)
    ROLODEX_BROWSER_PATH=/path/to/chrome   use this browser instead of Playwright's Chromium

Each run signs up one fresh account, which counts against the sign-up throttle (10 per IP per
15 minutes); ./runner.sh browser clears that counter in its throwaway database first.

Exit codes: 0 pass (or skipped), 1 failed, 2 no server.
"""
import os
import re
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

BASE = os.environ.get('BASE_URL', 'http://127.0.0.1:5000').rstrip('/')
REQUIRED = os.environ.get('ROLODEX_REQUIRE_BROWSER', '0') not in ('', '0')
BROWSER_PATH = os.environ.get('ROLODEX_BROWSER_PATH', '')
TIMEOUT_MS = 10_000
PASSWORD = 'correct-horse-battery'

IMPORT_CSV = (
    'name,email,phone,company,title\n'
    'Grace Hopper,grace@navy.example,,U.S. Navy,Rear Admiral\n'
    'Alan Turing,,(555) 019-1200,Bletchley Park,Cryptanalyst\n'
    'Katherine Johnson,katherine@nasa.example,,NASA,Mathematician\n'
)

PASS = 0
FAIL = 0


def preflight():
    """Exit 2 with one actionable line when nothing answers at BASE_URL."""
    try:
        urllib.request.urlopen(BASE + '/health', timeout=5).read()
    except urllib.error.HTTPError:
        pass  # something is serving; the tests will report what is wrong
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, 'reason', e)
        print(f'browser: no server at {BASE} ({reason}). Start one with ./runner.sh up, or set BASE_URL.',
              file=sys.stderr)
        sys.exit(2)


def unavailable(why):
    """No browser to drive: skip, unless this run is required to have one."""
    howto = ('in a virtualenv, pip install -r tests/requirements-browser.txt && '
             'python3 -m playwright install chromium')
    if REQUIRED:
        print(f'browser: FAILED, {why} and ROLODEX_REQUIRE_BROWSER is set. Fix: {howto}', file=sys.stderr)
        sys.exit(1)
    print(f'browser: SKIPPED, {why}; the web UI was not tested. To run these tests: {howto}')
    sys.exit(0)


def one_line(error):
    """Playwright errors carry a long call log; keep the lines that say what went wrong."""
    lines = [line.strip() for line in str(error).splitlines() if line.strip()]
    return ' | '.join(lines[:5]) or type(error).__name__


class Journeys:
    """One browser page, one account. The steps run in order and build on each other."""

    def __init__(self, page, expect):
        self.page = page
        self.expect = expect
        self.email = f'browser-{int(time.time() * 1000)}@example.test'
        self.problems = []      # page errors, console errors and CSP violations not yet reported
        self.expected = []      # (status, path) of failed requests the current step causes on purpose
        self.requests = []      # (method, path) of every request the page made
        self.in_flight = set()  # API requests the server has not answered yet
        page.on('pageerror', lambda e: self.problems.append(f'page error: {e}'))
        page.on('console', self._console)
        page.on('request', self._request)
        page.on('requestfinished', lambda r: self.in_flight.discard(r))
        page.on('requestfailed', lambda r: self.in_flight.discard(r))
        page.expose_function('reportCspViolation',
                             lambda text: self.problems.append(f'CSP violation: {text}'))
        page.add_init_script(
            "document.addEventListener('securitypolicyviolation', (e) => "
            "window.reportCspViolation(`${e.violatedDirective} blocked ${e.blockedURI}`));")

    def _request(self, request):
        path = urlsplit(request.url).path
        self.requests.append((request.method, path))
        if path.startswith('/api/'):
            self.in_flight.add(request)

    def _console(self, message):
        if message.type != 'error':
            return
        url = message.location.get('url', '')
        for status, path in self.expected:
            if urlsplit(url).path == path and f'status of {status}' in message.text:
                self.expected.remove((status, path))
                return
        self.problems.append(f'console error: {message.text} ({url})')

    def test(self, name, fn):
        global PASS, FAIL
        errors = []
        try:
            fn()
        except AssertionError as e:
            errors.append(one_line(e))
        except Exception as e:
            errors.append(f'{type(e).__name__}: {one_line(e)}')
        try:
            self.page.evaluate('1')  # a round trip, so errors already raised in the page are delivered
        except Exception as e:
            errors.append(one_line(e))
        errors += self.problems
        self.problems.clear()
        self.expected.clear()
        if not errors:
            PASS += 1
            print(f'  ✓ {name}')
            return True
        FAIL += 1
        print(f'  ✗ {name}: {"; ".join(errors)}')
        self.in_flight.clear()
        try:
            self.page.goto(BASE + '/')  # close any dialog left open, so later steps start clean
        except Exception:
            pass  # the next step will report it
        return False

    # ── Page helpers ──────────────────────────────────────────────────
    def response_to(self, method, path):
        """Context manager that waits for the server's answer to one request."""
        return self.page.expect_response(
            lambda r: r.request.method == method and urlsplit(r.url).path.startswith(path))

    def click_and_wait(self, selector, method, path, status=200):
        with self.response_to(method, path) as info:
            self.page.locator(selector).click()
        response = info.value
        assert response.status == status, \
            f'{method} {path}: expected {status}, got {response.status} {response.text()[:200]}'

    def settle(self):
        """Wait until the server has answered everything the page sent.

        The UI updates the screen first and saves afterwards, possibly in more than one request,
        so a reload right after a visible change could cut a save off.
        """
        deadline = time.monotonic() + TIMEOUT_MS / 1000
        quiet = 0
        while quiet < 2:  # twice in a row: one save may send its next request after the last answer
            pending = sorted(f'{r.method} {urlsplit(r.url).path}' for r in self.in_flight)
            assert time.monotonic() < deadline, f'still waiting on {pending}'
            self.page.wait_for_timeout(50)  # the polling interval; this also delivers request events
            quiet = 0 if self.in_flight else quiet + 1

    def front(self):
        return self.page.locator('#drum .card.front')

    def total(self, count):
        """The counter reads "<open> / <count>"."""
        self.expect(self.page.locator('#counter')).to_have_text(re.compile(rf'/ {count}$'))

    def signed_in(self):
        self.expect(self.page.locator('#auth')).to_be_hidden()
        self.expect(self.page.locator('#status')).to_contain_text(self.email)
        self.expect(self.page.locator('#btn-signout')).to_be_visible()

    def signed_out(self):
        self.expect(self.page.locator('#auth')).to_be_visible()
        self.expect(self.page.locator('#status')).not_to_contain_text(self.email)
        self.expect(self.page.locator('#btn-signout')).to_be_hidden()

    def reload(self):
        self.settle()
        self.page.reload()
        self.signed_in()

    def submit_credentials(self, password, path, status):
        auth = self.page.locator('#auth')
        auth.get_by_label('Email').fill(self.email)
        auth.get_by_label('Password').fill(password)
        self.click_and_wait('#auth-submit', 'POST', path, status)

    def field(self, name):
        # By name: the script reads the form through these, and labels may repeat elsewhere in it
        return self.page.locator(f'#editor-form [name="{name}"]')

    def fill_card(self, **values):
        for name, value in values.items():
            self.field(name).fill(value)

    def new_card(self, **values):
        self.page.locator('#btn-new').click()
        self.expect(self.page.locator('#editor')).to_be_visible()
        self.fill_card(**values)
        self.save_card()

    def save_card(self):
        """File the open card. A failed save shows up as a console error, and on the next reload."""
        self.page.locator('#btn-save').click()
        self.expect(self.page.locator('#editor')).to_be_hidden()
        self.settle()

    def open_front_card(self):
        self.page.locator('#stage').press('Enter')
        self.expect(self.page.locator('#editor')).to_be_visible()
        self.settle()  # whatever the editor loads about the card

    def search(self, text):
        self.page.locator('#search').fill(text)

    # ── Accounts ──────────────────────────────────────────────────────
    def sign_up(self):
        self.page.goto(BASE + '/')
        self.signed_out()
        self.page.locator('#auth-switch').click()
        self.submit_credentials(PASSWORD, '/api/v1/auth/signup', 201)
        self.signed_in()
        self.total(0)

    def sign_out(self):
        self.page.locator('#btn-signout').click()
        self.signed_out()
        self.settle()
        self.page.reload()  # the session is gone on the server, not just hidden on screen
        self.signed_out()

    def wrong_password(self):
        self.expected.append((401, '/api/v1/auth/login'))
        self.submit_credentials('wrong-password-here', '/api/v1/auth/login', 401)
        self.expect(self.page.locator('#auth-error')).to_contain_text('incorrect')
        self.signed_out()

    def sign_in(self):
        self.submit_credentials(PASSWORD, '/api/v1/auth/login', 200)
        self.signed_in()

    # ── Cards ─────────────────────────────────────────────────────────
    def create_card(self):
        self.new_card(first='Ada', last='Quillfeather', company='Analytical Engines')
        self.expect(self.front()).to_contain_text('Quillfeather')
        self.total(1)

    def card_survives_reload(self):
        self.reload()
        self.total(1)
        self.expect(self.front()).to_contain_text('Quillfeather')
        self.expect(self.front()).to_contain_text('Analytical Engines')

    def edit_card(self):
        # Double-click by position: the app hit-tests the 3D cards itself, so the event
        # lands on the stage rather than on the card's own element
        box = self.front().locator('.card-name').bounding_box()
        self.page.mouse.dblclick(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
        self.expect(self.page.locator('#editor')).to_be_visible()
        self.expect(self.field('last')).to_have_value('Quillfeather')
        self.settle()
        self.fill_card(company='Difference Engines', phone='(555) 010-4242')
        self.save_card()
        self.expect(self.front()).to_contain_text('Difference Engines')
        self.reload()
        self.total(1)
        self.expect(self.front()).to_contain_text('Difference Engines')
        self.expect(self.front()).to_contain_text('(555) 010-4242')

    def edit_button_on_a_phone(self):
        self.page.set_viewport_size({'width': 390, 'height': 844})
        try:
            # By position, like edit_card
            box = self.front().locator('.card-edit').bounding_box()
            self.page.mouse.click(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
            self.expect(self.field('last')).to_have_value('Quillfeather')
            self.expect(self.page.locator('#editor')).to_be_visible()
            self.settle()
            self.page.locator('#btn-cancel').click()
            self.expect(self.page.locator('#editor')).to_be_hidden()
        finally:
            self.page.set_viewport_size({'width': 1280, 'height': 900})

    def delete_card(self):
        editor, delete = self.page.locator('#editor'), self.page.locator('#btn-delete')
        armed = re.compile('again', re.IGNORECASE)

        def deletes():
            return [path for method, path in self.requests if method == 'DELETE']

        self.open_front_card()
        delete.click()  # first click only arms the button
        self.expect(delete).to_have_text(armed)
        self.expect(editor).to_be_visible()
        self.page.locator('#btn-cancel').click()
        self.expect(editor).to_be_hidden()
        self.total(1)
        assert not deletes(), f'one click already sent DELETE {deletes()}'

        self.open_front_card()
        self.expect(delete).not_to_have_text(armed)  # cancelling disarms it
        delete.click()
        self.expect(delete).to_have_text(armed)
        self.click_and_wait('#btn-delete', 'DELETE', '/api/v1/contacts/')
        self.expect(editor).to_be_hidden()
        self.total(0)
        self.reload()
        self.total(0)

    # ── Import ────────────────────────────────────────────────────────
    def preview_import(self):
        self.page.locator('#file-import').set_input_files(
            files=[{'name': 'contacts.csv', 'mimeType': 'text/csv', 'buffer': IMPORT_CSV.encode()}])
        self.expect(self.page.locator('#import-review')).to_be_visible()
        rows = self.page.locator('#import-rows').get_by_role('listitem')
        for name in ('Grace Hopper', 'Alan Turing', 'Katherine Johnson'):
            self.expect(rows.filter(has_text=name)).to_have_count(1)
        self.total(0)
        assert ('POST', '/api/v1/import') not in self.requests, 'the preview already filed the cards'

    def confirm_import(self):
        self.click_and_wait('#btn-import-confirm', 'POST', '/api/v1/import')
        self.expect(self.page.locator('#import-review')).to_be_hidden()
        self.total(3)
        self.reload()
        self.total(3)

    # ── Search ────────────────────────────────────────────────────────
    def search_cards(self):
        self.search('hopper')
        self.total(1)
        self.expect(self.front()).to_contain_text('Hopper')
        self.search('bletchley')  # matches a company, not only names
        self.total(1)
        self.expect(self.front()).to_contain_text('Turing')
        self.search('nobody-by-this-name')
        self.total(0)
        self.expect(self.front()).to_contain_text('No match')
        self.search('')
        self.total(3)

    # ── Duplicates ────────────────────────────────────────────────────
    def merge_duplicates(self):
        # The editor does no duplicate check, so this makes a second card for an imported person
        self.new_card(first='Alan', last='Turing', email='alan@bletchley.example')
        self.total(4)
        self.page.locator('#btn-duplicates').click()
        self.expect(self.page.locator('#duplicates-review')).to_be_visible()
        pair = self.page.locator('#duplicates-rows').get_by_role('listitem').filter(has_text='Alan Turing')
        self.expect(pair).to_have_count(1)
        pair.get_by_role('button', name='Review merge').click()
        self.expect(self.page.locator('#merge-review')).to_be_visible()
        self.click_and_wait('#btn-merge-confirm', 'POST', '/api/v1/merge')
        self.expect(self.page.locator('#merge-review')).to_be_hidden()
        self.expect(pair).to_have_count(0)
        self.page.locator('#btn-duplicates-close').click()
        self.expect(self.page.locator('#duplicates-review')).to_be_hidden()
        self.total(3)
        self.reload()
        self.total(3)
        self.search('turing')
        self.total(1)
        # One card now holds what each of the two had
        self.expect(self.front()).to_contain_text('(555) 019-1200')
        self.expect(self.front()).to_contain_text('alan@bletchley.example')
        self.search('')
        self.total(3)

    # ── Tags and reminders ────────────────────────────────────────────
    def tag_card(self):
        self.search('hopper')
        self.total(1)
        self.open_front_card()
        self.page.locator('#tag-input').fill('Navy')
        self.page.locator('#tag-input').press('Enter')
        self.page.locator('#tag-input').fill('<b>pioneer</b>')  # left unadded: filing the card adds it
        self.save_card()
        self.reload()
        self.total(3)
        self.page.locator('#tag-filter').select_option('navy')
        self.total(1)
        self.expect(self.front()).to_contain_text('Hopper')
        self.expect(self.front()).to_contain_text('<b>pioneer</b>')  # shown as text, not markup
        self.page.locator('#tag-filter').select_option('')
        self.total(3)

        self.search('hopper')
        self.open_front_card()
        self.page.get_by_role('button', name='Remove tag Navy').click()
        self.save_card()
        self.expect(self.front()).to_contain_text('pioneer')
        self.expect(self.page.locator('#tag-filter option[value="navy"]')).to_have_count(0)
        self.search('')
        self.total(3)

    def add_reminder(self, title, due):
        self.page.locator('#reminder-form [name="reminder_title"]').fill(title)
        self.page.locator('#reminder-form [name="reminder_due"]').fill(due)
        self.click_and_wait('#btn-reminder-add', 'POST', '/api/v1/contacts/', 201)
        self.expect(self.reminder(title)).to_have_count(1)

    def reminder(self, title):
        return self.page.locator('#reminder-rows').get_by_role('listitem').filter(has_text=title)

    def overdue_reminders(self):
        overdue = self.page.locator('#btn-overdue')
        self.expect(overdue).to_be_hidden()
        self.search('turing')
        self.total(1)
        self.open_front_card()
        self.add_reminder('Return the book', '2020-01-02')
        self.add_reminder('Plan the party', '2099-01-02')
        self.expect(self.reminder('Return the book')).to_contain_text('Overdue')
        self.expect(self.reminder('Plan the party')).not_to_contain_text('Overdue')
        self.page.locator('#btn-cancel').click()
        self.expect(self.front()).to_contain_text('1 overdue')

        self.reload()  # the desk shows it without opening the card
        self.total(3)
        self.expect(overdue).to_have_text('Overdue (1)')
        overdue.click()
        self.total(1)
        self.expect(self.front()).to_contain_text('Turing')

        self.open_front_card()
        self.reminder('Return the book').get_by_role('button', name='Mark done').click()
        self.expect(self.reminder('Return the book')).to_contain_text('Done')
        delete = self.reminder('Plan the party').locator('.danger')
        delete.click()  # first click only arms the button
        self.expect(self.reminder('Plan the party')).to_have_count(1)
        delete.click()
        self.expect(self.reminder('Plan the party')).to_have_count(0)
        self.page.locator('#btn-cancel').click()
        self.expect(overdue).to_be_hidden()  # nothing overdue is left, so the filter is off again
        self.total(3)
        self.expect(self.page.locator('.card-overdue')).to_have_count(0)

    # ── Export ────────────────────────────────────────────────────────
    def export_cards(self):
        with self.page.expect_download() as info:
            self.page.locator('#btn-export').click()
        download = info.value
        with open(download.path(), encoding='utf-8') as f:
            content = f.read()
        missing = [n for n in ('Hopper', 'Turing', 'Johnson') if n not in content]
        assert not missing, f'{download.suggested_filename} is missing {missing}'


def run(page, expect):
    j = Journeys(page, expect)
    print('[Accounts]')
    if not j.test('sign up creates an account and signs in', j.sign_up):
        return  # every other journey needs the account
    j.test('sign out hides the cards and ends the session', j.sign_out)
    j.test('wrong password shows an error', j.wrong_password)
    j.test('sign in again', j.sign_in)

    print('\n[Cards]')
    j.test('create a card', j.create_card)
    j.test('the card survives a reload', j.card_survives_reload)
    j.test('edit the card', j.edit_card)
    j.test('the Edit button opens the card at phone size', j.edit_button_on_a_phone)
    j.test('deleting needs a second confirming click', j.delete_card)

    print('\n[Import, search, duplicates, tags, reminders, export]')
    j.test('CSV import shows a preview and files nothing yet', j.preview_import)
    j.test('confirming the preview files the cards', j.confirm_import)
    j.test('search filters the cards', j.search_cards)
    j.test('find a duplicate pair and merge it', j.merge_duplicates)
    j.test('tag a card, filter by the tag, remove it', j.tag_card)
    j.test('overdue reminders show on the desk until done', j.overdue_reminders)
    j.test('export downloads the cards as a file', j.export_cards)


def main():
    print('Rolodex Browser Smoke Tests')
    print(f'Target: {BASE}')
    print()
    preflight()
    try:
        from playwright.sync_api import Error as PlaywrightError, expect, sync_playwright
    except ImportError as e:
        unavailable(f'Playwright is not installed ({e})')

    expect.set_options(timeout=TIMEOUT_MS)
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(executable_path=BROWSER_PATH or None)
        except PlaywrightError as e:
            if not BROWSER_PATH and "Executable doesn't exist" in str(e):
                unavailable("Playwright's Chromium is not installed")
            print(f'browser: could not start the browser: {one_line(e)}', file=sys.stderr)
            sys.exit(1)
        page = browser.new_page(viewport={'width': 1280, 'height': 900})
        page.set_default_timeout(TIMEOUT_MS)
        run(page, expect)
        browser.close()

    # ── Summary ────────────────────────────────────────────────────────
    total = PASS + FAIL
    print(f'\n{"=" * 44}')
    print(f'Results: {PASS}/{total} passed', end='')
    if FAIL:
        print(f', {FAIL} failed ✗')
        sys.exit(1)
    else:
        print(' — all OK ✓')


if __name__ == '__main__':
    main()
