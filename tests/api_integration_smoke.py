#!/usr/bin/env python3
"""
Rolodex API integration smoke tests.
Tests all production endpoints end-to-end.

Usage:
    python3 tests/api_integration_smoke.py            # against localhost:5000
    BASE_URL=http://myhost:8080 python3 tests/api_integration_smoke.py
"""
import json
import urllib.request
import urllib.error
import sys
import os

BASE = os.environ.get('BASE_URL', 'http://127.0.0.1:5000')
PASS = 0
FAIL = 0


def test(name, fn):
    global PASS, FAIL
    try:
        fn()
        PASS += 1
        print(f'  ✓ {name}')
    except AssertionError as e:
        FAIL += 1
        print(f'  ✗ {name}: {e}')
    except Exception as e:
        FAIL += 1
        print(f'  ✗ {name}: {type(e).__name__}: {e}')


import http.cookiejar
import threading
import time

def new_opener():
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

OPENER = new_opener()


def request(method, path, body=None, expect=200, opener=None):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={'Content-Type': 'application/json'} if body is not None else {},
                                 method=method)
    try:
        resp = (opener or OPENER).open(req, timeout=10)
    except urllib.error.HTTPError as e:
        resp = e
    status = resp.code if isinstance(resp, urllib.error.HTTPError) else resp.status
    assert status == expect, f'expected {expect}, got {status}'
    ct = resp.headers.get('content-type', '')
    text = resp.read().decode()
    if 'json' in ct:
        return json.loads(text)
    return text


def status_of(method, path, body=None, opener=None):
    """Like request(), but returns the status code instead of asserting one."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={'Content-Type': 'application/json'} if body is not None else {},
                                 method=method)
    try:
        with (opener or OPENER).open(req, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


def sign_up(email, password='correct-horse-battery'):
    """Create an account and return an opener that holds its session cookie."""
    opener = new_opener()
    request('POST', '/api/v1/auth/signup', {'email': email, 'password': password}, expect=201, opener=opener)
    return opener


def preflight():
    """Exit 2 with one actionable line when nothing answers at BASE_URL."""
    try:
        urllib.request.urlopen(BASE + '/health', timeout=5).read()
    except urllib.error.HTTPError:
        pass  # something is serving; the tests will report what is wrong
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, 'reason', e)
        print(f'smoke: no server at {BASE} ({reason}). Start one with ./runner.sh up, or set BASE_URL.',
              file=sys.stderr)
        sys.exit(2)


def main():
    print('Rolodex API Integration Smoke Tests')
    print(f'Target: {BASE}')
    print()
    preflight()

    # Each run uses a fresh account, so test data never mixes with real accounts
    global OPENER
    run_id = str(int(time.time() * 1000))
    try:
        OPENER = sign_up(f'smoke-{run_id}@example.test')
        other = sign_up(f'smoke-other-{run_id}@example.test')
    except Exception as e:
        print(f'  ✗ sign up test accounts: {e}')
        print(f'smoke: sign-up failed ({e}) at {BASE}', file=sys.stderr)
        sys.exit(1)
    anon = new_opener()

    print('[Accounts]')
    test('signed-out contact list returns 401', lambda: request('GET', '/api/v1/contacts', expect=401, opener=anon))
    test('401 body names the sign-in call', lambda: assert_in('/api/v1/auth/login', request('GET', '/api/v1/contacts', expect=401, opener=anon)['hint']))
    test('signed-out /get_contacts returns 401', lambda: request('GET', '/get_contacts', expect=401, opener=anon))
    test('wrong password returns 401', lambda: request('POST', '/api/v1/auth/login', {'email': f'smoke-{run_id}@example.test', 'password': 'wrong-password-here'}, expect=401, opener=anon))
    test('duplicate signup returns 409 without revealing the account', lambda: assert_equal(request('POST', '/api/v1/auth/signup', {'email': f'smoke-{run_id}@example.test', 'password': 'correct-horse-battery'}, expect=409, opener=anon)['error'], "Couldn't create an account with that email. If you already have one, sign in instead."))
    test('GET /api/v1/auth/me is empty when signed out', lambda: assert_equal(request('GET', '/api/v1/auth/me', opener=anon)['email'], None))
    test('GET /api/v1/auth/me returns the signed-in email', lambda: assert_equal(request('GET', '/api/v1/auth/me', opener=OPENER)['email'], f'smoke-{run_id}@example.test'))

    isolation = {}

    def create_isolation_contact():
        isolation['id'] = request('POST', '/api/v1/contacts', {'name': 'Isolation Check'}, expect=201)['contact']['id']

    test('create contact as first account', create_isolation_contact)
    test('other account cannot see the contact', lambda: assert_equal(
        [c for c in request('GET', '/api/v1/contacts', opener=other) if c['id'] == isolation['id']], []))
    test('other account cannot edit the contact', lambda: request(
        'PUT', f"/api/v1/contacts/{isolation['id']}", {'name': 'Hijacked'}, expect=404, opener=other))
    test('other account cannot add a reminder to the contact', lambda: request(
        'POST', f"/api/v1/contacts/{isolation['id']}/reminders", {'title': 'x', 'due_date': '2026-12-01'}, expect=404, opener=other))
    test('other account cannot read the contact reminders', lambda: assert_equal(
        request('GET', f"/api/v1/contacts/{isolation['id']}/reminders", opener=other)['reminders'], []))
    test('other account delete does not remove the contact', lambda: (
        request('DELETE', f"/api/v1/contacts/{isolation['id']}", expect=200, opener=other),
        assert_equal(any(c['id'] == isolation['id'] for c in request('GET', '/api/v1/contacts', opener=OPENER)), True)))
    test('owner can delete the contact', lambda: request('DELETE', f"/api/v1/contacts/{isolation['id']}", expect=200, opener=OPENER))

    # ── 1. Health & Readiness ──────────────────────────────────────────
    print('[Health]')
    test('GET /health returns healthy', lambda: (
        assert_equal(request('GET', '/health')['status'], 'healthy')
    ))
    test('GET /ready returns ready', lambda: (
        assert_equal(request('GET', '/ready')['status'], 'ready')
    ))

    # ── 2. Static files ────────────────────────────────────────────────
    print('[Static Files]')
    test('GET / returns HTML', lambda: (
        assert_in('<!doctype html>', request('GET', '/', expect=200).lower())
    ))
    test('GET /app.js returns 404 (classic UI removed)', lambda: (
        request('GET', '/app.js', expect=404)
    ))
    test('GET /vintage/app.js returns JS', lambda: (
        assert_in('function', request('GET', '/vintage/app.js', expect=200))
    ))

    # ── 3. Legacy API ──────────────────────────────────────────────────
    print('[Legacy API]')
    test('GET /get_contacts returns list', lambda: (
        assert_isinstance(request('GET', '/get_contacts'), list)
    ))
    # Never post a real list with OPENER: /save_contacts replaces all of the account's contacts
    def save_contacts_rejects_non_list():
        request('POST', '/save_contacts', {'not': 'a list'}, expect=400)
    test('POST /save_contacts rejects non-list', save_contacts_rejects_non_list)

    # ── 4. v1 API — CRUD ──────────────────────────────────────────────
    print('[v1 API — CRUD]')
    created_id = None

    def create_test_contact():
        nonlocal created_id
        result = request('POST', '/api/v1/contacts', {
            'name': 'Integration Test',
            'phone': '555-000-0000',
            'email': 'test@integrate.com',
            'tags': ['test', 'integration'],
            'birthday': '1990-01-01',
            'notes': 'Created by smoke test'
        }, expect=201)
        assert_equal(result['status'], 'ok')
        created_id = result['contact']['id']
        assert_isinstance(created_id, str)
    test('POST /api/v1/contacts creates contact', create_test_contact)

    def reject_bad_tags_type():
        request('POST', '/api/v1/contacts', {'name': 'Bad Tags', 'tags': 'work'}, expect=400)
    test('POST /api/v1/contacts rejects tags that are not a list', reject_bad_tags_type)

    def created_at_is_iso():
        contacts = request('GET', '/api/v1/contacts')
        stamp = contacts[0].get('createdAt', '')
        assert 'T' in stamp, f'createdAt {stamp!r} is not ISO 8601'
    test('GET /api/v1/contacts returns ISO 8601 timestamps', created_at_is_iso)

    def list_contacts():
        contacts = request('GET', '/api/v1/contacts')
        assert_isinstance(contacts, list)
        assert_gt(len(contacts), 0)
    test('GET /api/v1/contacts lists contacts', list_contacts)

    def search_contacts():
        results = request('GET', '/api/v1/contacts?search=integration')
        assert_gt(len(results), 0)
    test('GET /api/v1/contacts?search= works', search_contacts)

    def tag_filter():
        results = request('GET', '/api/v1/contacts?tag=test')
        assert_gt(len(results), 0)
    test('GET /api/v1/contacts?tag= works', tag_filter)

    def update_contact():
        result = request('PUT', f'/api/v1/contacts/{created_id}', {
            'name': 'Updated Test',
            'phone': '555-111-1111'
        })
        assert_equal(result['contact']['name'], 'Updated Test')
    test('PUT /api/v1/contacts/:id updates contact', update_contact)

    def update_is_partial():
        # The UI saves tags on their own, after a save that does not mention them
        path = f'/api/v1/contacts/{created_id}'
        assert_equal(request('PUT', path, {'tags': ['test', 'solo']})['contact']['name'], 'Updated Test')
        assert_equal(request('PUT', path, {'phone': '555-2'})['contact']['tags'], ['test', 'solo'])
        assert_equal(request('PUT', path, {'phone': None})['contact']['phone'], '')
    test('PUT changes only the fields it is sent; null clears a text field', update_is_partial)

    def bad_field_values_are_400():
        path = f'/api/v1/contacts/{created_id}'
        for body in ({'phone': '5' * 101}, {'name': 'n' * 256}, {'phone': 5551234}, {'phone': {'a': 1}},
                     {'notes': 'nul\x00'}, {'tags': ['nul\x00']}, {'name': 'half \ud800'}):
            assert_equal((body, status_of('POST', '/api/v1/contacts', {'name': 'Bad', **body})), (body, 400))
            assert_equal((body, status_of('PUT', path, body)), (body, 400))
        assert_equal(status_of('POST', '/api/v1/contacts', {'name': 'Bad', 'id': 'i' * 256}), 400)
        assert_equal(status_of('GET', '/api/v1/contacts?search=%00'), 400)
        assert_equal(status_of('DELETE', '/api/v1/contacts/a%00'), 400)
        assert_in('phone', request('PUT', path, {'phone': '5' * 101}, expect=400)['error'])
    test('wrong types, over-long values and unstorable text are a 400, not a 500', bad_field_values_are_400)

    def bad_auth_values_are_400():
        for route in ('signup', 'login'):
            for email in ('a' * 400 + '@x.test', 'nul\x00@x.test'):
                assert_equal(status_of('POST', f'/api/v1/auth/{route}',
                                       {'email': email, 'password': 'correct-horse-battery'}, opener=anon), 400)
    test('sign-up and sign-in reject emails the database cannot hold', bad_auth_values_are_400)

    def search_wildcards_are_literal():
        contact_id = request('POST', '/api/v1/contacts', {'name': 'Percy Cent', 'notes': '100% wool', 'tags': ['fabric']}, expect=201)['contact']['id']
        names = lambda query: [c['name'] for c in request('GET', f'/api/v1/contacts?{query}')]
        assert_equal(names('search=%25'), ['Percy Cent'])
        assert_equal(names('search=_'), [])
        assert_equal(names('search=percy&tag=FABRIC'), ['Percy Cent'])
        assert_equal(names('search=percy&tag=test'), [])
        request('DELETE', f'/api/v1/contacts/{contact_id}')
    test('search treats % and _ literally and combines with tag', search_wildcards_are_literal)

    def reminder_and_activity_input():
        reminders, activities = (f'/api/v1/contacts/{created_id}/{kind}' for kind in ('reminders', 'activities'))
        for body in ({'title': 't' * 256, 'due_date': '2026-12-01'}, {'title': 't', 'due_date': '2' * 51},
                     {'title': 't', 'due_date': 'next spring'}, {'title': 't', 'due_date': '2026-02-31'}):
            assert_equal((body, status_of('POST', reminders, body)), (body, 400))
        for body in ({'type': 't' * 51, 'subject': 's'}, {'type': 'call', 'subject': 's' * 256},
                     {'type': 'call', 'subject': 's', 'timestamp': 'yesterday'}):
            assert_equal((body, status_of('POST', activities, body)), (body, 400))
        for due in ('2026-12-01', '2026-12-01T09:30', '2026-12-01T09:30:00.000Z'):
            assert_equal(request('POST', reminders, {'title': 'ok', 'due_date': due}, expect=201)['due_date'], due)
        assert_equal(len(request('GET', reminders)['reminders']), 3)
        request('POST', activities, {'type': 'call', 'subject': 'ok'}, expect=201)
    test('reminders and activities reject over-long text and invalid dates with a 400', reminder_and_activity_input)

    def get_tags():
        tags = request('GET', '/api/v1/tags')
        assert_isinstance(tags, list)
        tag_names = [t['name'] for t in tags]
        assert_in('test', tag_names)
    test('GET /api/v1/tags returns all tags', get_tags)

    def delete_contact():
        result = request('DELETE', f'/api/v1/contacts/{created_id}')
        assert_equal(result['status'], 'ok')
    test('DELETE /api/v1/contacts/:id deletes contact', delete_contact)

    # ── 5. Duplicate detection ─────────────────────────────────────────
    print('[Duplicate Detection]')
    def find_dupes():
        result = request('GET', '/api/v1/duplicates')
        assert_isinstance(result, list)
    test('GET /api/v1/duplicates returns list', find_dupes)

    # ── 5b. Import ─────────────────────────────────────────────────────
    print('[Import]')
    import_opener = sign_up(f'smoke-import-{run_id}@example.test')

    def upload(path, filename, data, opener, expect):
        boundary = f'----rolodex-smoke-{time.time_ns()}'
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                'Content-Type: application/octet-stream\r\n\r\n').encode() + data + f'\r\n--{boundary}--\r\n'.encode()
        req = urllib.request.Request(BASE + path, data=body, method='POST',
                                     headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
        try:
            resp = opener.open(req, timeout=10)
        except urllib.error.HTTPError as e:
            resp = e
        assert_equal(resp.code, expect)
        return json.loads(resp.read().decode())

    def upload_import(filename, data, opener=import_opener, expect=200):
        return upload('/api/v1/import', filename, data, opener, expect)

    def preview_import(filename, data, expect=200):
        return upload('/api/v1/import/preview', filename, data, import_opener, expect)

    ann_vcf = b'BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Ann Lee\r\nTEL:5551234\r\nEMAIL:ann@x.test\r\nEND:VCARD\r\n'
    test('vCard import creates the contact', lambda: assert_equal(upload_import('a.vcf', ann_vcf)['new'], 1))
    test('re-importing the same vCard adds nothing', lambda: (
        assert_equal(upload_import('a.vcf', ann_vcf)['new'], 0),
        assert_equal(len(request('GET', '/api/v1/contacts', opener=import_opener)), 1)))
    test('re-import reports the skipped duplicate', lambda: assert_equal(
        upload_import('a.vcf', ann_vcf)['skipped_duplicates'], 1))
    test('CSV from Excel (UTF-8 BOM) imports the name column', lambda: assert_equal(
        upload_import('b.csv', b'\xef\xbb\xbfName,Phone\r\nBob Ray,555\r\n')['new'], 1))
    test('short CSV row does not crash the import', lambda: assert_equal(
        upload_import('c.csv', b'name,phone,tags\nCara,5550001\n')['new'], 1))
    test('duplicates within one file are imported once', lambda: (
        assert_equal(upload_import('d.csv', b'name,email\nDan Fox,dan@x.test\nDaniel Fox,dan@x.test\n')['new'], 1),
        assert_equal(upload_import('d.csv', b'name,email\nDan Fox,dan@x.test\n')['skipped_duplicates'], 1)))
    test('same name with a different email is imported and flagged as possible', lambda: (
        assert_equal(upload_import('e.csv', b'name,email\nBob Ray,other@x.test\n')['new'], 1),
        assert_equal(upload_import('f.csv', b'name,email\nBob Ray,third@x.test\n')['possible_duplicates'], 1)))
    test('duplicates endpoint still reports a shared email', lambda: (
        request('POST', '/api/v1/contacts', {'name': 'Eve One', 'email': 'shared@x.test'}, expect=201, opener=import_opener),
        request('POST', '/api/v1/contacts', {'name': 'Eve One Two', 'email': 'SHARED@x.test'}, expect=201, opener=import_opener),
        assert_in('email match', json.dumps(request('GET', '/api/v1/duplicates', opener=import_opener)))))

    def shared_phone_is_not_a_duplicate():
        family = b'name,phone\nJo Park,(555) 777-0001\nMin Park,555-777-0001\nJo Reed,5557770001\nMom,5557770001\n'
        assert_equal(upload_import('h.csv', family)['new'], 4)
        again = upload_import('h.csv', family)
        assert_equal((again['new'], again['skipped_duplicates']), (0, 4))
    test('people sharing a phone are all imported, once', shared_phone_is_not_a_duplicate)
    test('people sharing an email with different first names are imported', lambda: assert_equal(
        upload_import('i.csv', b'name,email\nKim Oda,oda@x.test\nRei Oda,oda@x.test\nReiko Oda,oda@x.test\n')['new'], 2))

    def preview_writes_nothing():
        before = len(request('GET', '/api/v1/contacts', opener=import_opener))
        preview = preview_import('p.csv', b'name,email\nPam Quill,pam@x.test\nDan Fox,dan@x.test\n')
        assert_equal(preview['counts']['new'], 1)
        assert_equal(preview['counts']['skipped'], 1)
        assert_equal(len(request('GET', '/api/v1/contacts', opener=import_opener)), before)
    test('import preview reports counts without writing', preview_writes_nothing)
    test('import preview explains why a row is skipped', lambda: assert_in(
        'same email', json.dumps(preview_import('p.csv', b'name,email\nDan Fox,dan@x.test\n')['rows'])))

    def merge_keeps_survivor():
        keep = request('POST', '/api/v1/contacts', {'name': 'Hal Keep', 'phone': '111', 'notes': 'kept note'}, expect=201, opener=import_opener)['contact']
        other = request('POST', '/api/v1/contacts', {'name': 'Hal Keep', 'phone': '222', 'email': 'hal@x.test', 'notes': 'other note'}, expect=201, opener=import_opener)['contact']
        merged = request('POST', '/api/v1/merge', {'primary_id': keep['id'], 'secondary_id': other['id'], 'keep_existing': True}, opener=import_opener)['contact']
        assert_equal(merged['phone'], '111')
        assert_equal(merged['email'], 'hal@x.test')
        assert_in('kept note', merged['notes'])
        assert_in('other note', merged['notes'])
    test('merge with keep_existing keeps the survivor and fills blanks', merge_keeps_survivor)

    # Throwaway account whose whole list the next tests replace
    scratch = sign_up(f'smoke-scratch-{run_id}@example.test')
    cards = lambda: request('GET', '/api/v1/contacts', opener=scratch)
    as_json = lambda *contacts: json.dumps(contacts).encode()

    def import_converts_foreign_json():
        assert_equal(upload_import('n.json', as_json(
            {'id': 1, 'name': 'Ida One', 'phone': 5551001, 'email': None, 'tags': [7, None]}), scratch)['new'], 1)
        ida = cards()[0]
        assert_equal((ida['phone'], ida['email'], ida['tags']), ('5551001', '', ['7']))
    test('JSON import accepts numeric ids and phones and null fields', import_converts_foreign_json)

    def bad_import_files_are_400():
        before = cards()
        for name, data in (('t.json', as_json({'name': 'Ty', 'tags': 'work'})),
                           ('i.json', as_json({'name': 'Ty', 'id': {'a': 1}})),
                           ('p.csv', b'name,phone\nTy,' + b'5' * 101),
                           ('z.csv', b'name,phone\nT\x00y,5'),
                           ('f.csv', b'name,notes\nTy,' + b'n' * 140000)):
            upload_import(name, data, scratch, expect=400)
            preview_import(name, data, expect=400)
        # Year 10000 fits in Postgres but not in Python, so reading it back used to fail
        for stamp in ('nope', '10000-01-01'):
            assert_in('Ty', upload_import('d.json', as_json({'name': 'Ty', 'createdAt': stamp}), scratch, expect=400)['error'])
        # The list must still load: tags stored as a string used to turn every later read into a 500
        assert_equal(cards(), before)
    test('an import that cannot be stored is a 400 and leaves the list readable', bad_import_files_are_400)

    def vcard_with_parameters():
        upload_import('q.vcf', b'BEGIN:VCARD\r\nVERSION:3.0\r\nN;CHARSET=UTF-8:Ray;Quinn;;;\r\nFN;CHARSET=UTF-8:Quinn Ray\r\n'
                               b'item1.TEL;TYPE=CELL:5551002\r\nTEL:5551003\r\n 99\r\nEND:VCARD\r\n', scratch)
        assert_equal([c['phone'] for c in cards() if c['name'] == 'Quinn Ray'], ['5551002'])
    test('vCard import reads grouped and parameterised properties', vcard_with_parameters)

    def vcard_round_trip():
        card = {'name': 'Rae Lee, Jr.', 'company': 'Smith; Sons, Ltd', 'title': 'VP, Ops', 'phone': '5551004',
                'address': '1 Main St\nSpringfield; IL', 'notes': 'Paris, France; C:\\new\nsecond line ' + 'a few words ' * 20 + 'end'}
        contact_id = request('POST', '/api/v1/contacts', card, expect=201, opener=scratch)['contact']['id']
        vcf = request('POST', '/api/v1/bulk', {'action': 'export', 'ids': [contact_id], 'format': 'vcard'}, opener=scratch)
        assert max(len(line.encode()) for line in vcf.split('\r\n')) <= 75, 'long vCard lines must be folded'
        request('DELETE', f'/api/v1/contacts/{contact_id}', opener=scratch)
        upload_import('r.vcf', vcf.encode(), scratch)
        back = next(c for c in cards() if c['phone'] == card['phone'])
        assert_equal({k: back[k] for k in card}, card)
    test('a vCard export imports back unchanged', vcard_round_trip)

    def long_vcard_line_is_quick():
        started = time.monotonic()
        preview_import('slow.vcf', b'BEGIN:VCARD\r\nFN:Slow Line\r\nADR:;;' + b'a' * 16000 + b'\\\r\nEND:VCARD\r\n')
        assert time.monotonic() - started < 5, 'one long line held up the server'
    test('a long vCard line ending in a backslash is read quickly', long_vcard_line_is_quick)

    def bad_legacy_lists_are_refused():
        before = cards()
        for body, code in ((['x'], 400), ([{'name': 'x', 'tags': 'work'}], 400), ([{'name': 'x', 'createdAt': 'nope'}], 400),
                           ([{'id': 'twice', 'name': 'x'}, {'id': 'twice', 'name': 'y'}], 409)):
            assert_equal((body, status_of('POST', '/save_contacts', body, opener=scratch)), (body, code))
        assert_equal(cards(), before)
        request('POST', '/save_contacts', [{'name': 'No Id', 'phone': None}], opener=scratch)
        assert_equal([c['name'] for c in cards()], ['No Id'])
    test('/save_contacts refuses a bad list and keeps the old one', bad_legacy_lists_are_refused)

    def replaced_contacts_take_their_reminders():
        body = {'id': f'reused-{run_id}', 'name': 'Reused Id'}
        request('POST', '/save_contacts', [body], opener=scratch)
        path = f"/api/v1/contacts/{body['id']}/reminders"
        request('POST', path, {'title': 'private', 'due_date': '2026-12-01'}, expect=201, opener=scratch)
        request('POST', '/save_contacts', [body], opener=scratch)
        assert_equal(len(request('GET', path, opener=scratch)['reminders']), 1)
        request('POST', '/save_contacts', [], opener=scratch)
        request('POST', '/api/v1/contacts', body, expect=201, opener=other)
        assert_equal(request('GET', path, opener=other)['reminders'], [])
        request('DELETE', f"/api/v1/contacts/{body['id']}", opener=other)
    test('reminders of a contact dropped by /save_contacts never reach another account', replaced_contacts_take_their_reminders)

    def open_reminders_across_contacts():
        ids = [request('POST', '/api/v1/contacts', {'name': n}, expect=201, opener=scratch)['contact']['id'] for n in ('Rem A', 'Rem B')]
        made = [request('POST', f'/api/v1/contacts/{i}/reminders', {'title': t, 'due_date': d}, expect=201, opener=scratch)['id']
                for i, t, d in ((ids[0], 'late', '2020-01-01'), (ids[1], 'later', '2099-01-01'), (ids[1], 'finished', '2020-01-01'))]
        request('POST', f'/api/v1/reminders/{made[2]}/complete', opener=scratch)
        listed = lambda opener: [(r['contact_id'], r['title']) for r in request('GET', '/api/v1/reminders', opener=opener)['reminders']]
        assert_equal(listed(scratch), [(ids[0], 'late'), (ids[1], 'later')])
        assert not {i for i, _ in listed(other)} & set(ids), 'another account can see these reminders'
        for i in ids:
            request('DELETE', f'/api/v1/contacts/{i}', opener=scratch)
    test('GET /api/v1/reminders lists open reminders of this account only', open_reminders_across_contacts)

    def merge_rejects_bad_bodies():
        assert_equal(status_of('POST', '/api/v1/merge', [1], opener=scratch), 400)
        assert_equal(status_of('POST', '/api/v1/merge', {'primary_id': 'a', 'secondary_id': 'b', 'fields': 5}, opener=scratch), 400)
    test('merge rejects a list body and non-list fields with a 400', merge_rejects_bad_bodies)

    def merge_repairs_links():
        ids = [f'link-{run_id}-{n}' for n in 'pst']
        p, s, t = ids
        request('POST', '/save_contacts', [
            {'id': p, 'name': 'Pat Link', 'linked_contacts': [s]}, {'id': s, 'name': 'Pat Link', 'linked_contacts': [p, t]},
            {'id': t, 'name': 'Tam Link', 'linked_contacts': [p, s]}], opener=scratch)
        request('POST', f'/api/v1/contacts/{s}/reminders', {'title': 'moves', 'due_date': '2026-12-01'}, expect=201, opener=scratch)
        request('POST', '/api/v1/merge', {'primary_id': p, 'secondary_id': s}, opener=scratch)
        assert_equal({c['id']: c['linked_contacts'] for c in cards()}, {p: [t], t: [p]})
        assert_equal([r['title'] for r in request('GET', f'/api/v1/contacts/{p}/reminders', opener=scratch)['reminders']], ['moves'])
    test('merge leaves no self-links or repeated links and moves reminders', merge_repairs_links)

    def merge_keeps_contacts_added_meanwhile():
        ids = [f'race-{run_id}-{i}' for i in range(500)]
        request('POST', '/save_contacts', [{'id': i, 'name': i} for i in ids], opener=scratch)
        added, merging = [], threading.Event()
        merging.set()

        def keep_adding():
            while merging.is_set():
                added.append(request('POST', '/api/v1/contacts', {'name': 'Meanwhile'}, expect=201, opener=scratch)['contact']['id'])
        adder = threading.Thread(target=keep_adding)
        adder.start()
        try:
            for secondary in ids[1:21]:
                request('POST', '/api/v1/merge', {'primary_id': ids[0], 'secondary_id': secondary}, opener=scratch)
        finally:
            merging.clear()
            adder.join()
        kept = {c['id'] for c in cards()}
        lost = [i for i in added if i not in kept]
        assert added and not lost, f'{len(lost)} of {len(added)} contacts added during a merge were lost'
    test('contacts added while a merge runs are kept', merge_keeps_contacts_added_meanwhile)

    # ── 6. Bulk operations ────────────────────────────────────────────
    print('[Bulk Operations]')
    bulk_contact_id = None
    def bulk_tag():
        nonlocal bulk_contact_id
        # First create a contact to tag
        result = request('POST', '/api/v1/contacts', {
            'name': 'Bulk Test Contact',
            'tags': []
        }, expect=201)
        bulk_contact_id = result['contact']['id']
        # Now tag it via bulk
        result = request('POST', '/api/v1/bulk', {
            'action': 'tag',
            'ids': [bulk_contact_id],
            'tag': 'bulk-test'
        })
        assert_equal(result['status'], 'ok')
        assert_equal(result['tagged'], 'bulk-test')
    test('POST /api/v1/bulk tag works', bulk_tag)

    def bulk_export_formats():
        def export(fmt, expect=200):
            body = {'action': 'export', 'ids': [bulk_contact_id]}
            if fmt is not None:
                body['format'] = fmt
            return request('POST', '/api/v1/bulk', body, expect=expect)
        assert_equal(export(None)[0]['id'], bulk_contact_id)
        assert_equal(export('json')[0]['id'], bulk_contact_id)
        assert 'Bulk Test Contact' in export('csv')
        for fmt in ('vcard', 'vcf'):
            assert 'FN:Bulk Test Contact' in export(fmt), fmt
        for bad in ('xml', '', ['csv']):
            assert 'unknown export format' in export(bad, expect=400)['error'], bad
    test('POST /api/v1/bulk export accepts json/csv/vcard/vcf and rejects other formats', bulk_export_formats)

    def cross_site_writes_blocked():
        def post(headers):
            req = urllib.request.Request(BASE + '/api/v1/bulk', method='POST',
                                         data=json.dumps({'action': 'export', 'ids': [bulk_contact_id]}).encode(),
                                         headers={'Content-Type': 'application/json', **headers})
            try:
                with OPENER.open(req, timeout=10) as resp:
                    return resp.status
            except urllib.error.HTTPError as e:
                return e.code
        assert_equal(post({'Origin': 'http://evil.example'}), 403)
        assert_equal(post({'Origin': 'null'}), 403)
        assert_equal(post({'Sec-Fetch-Site': 'cross-site'}), 403)
        assert_equal(post({'Sec-Fetch-Site': 'same-site'}), 403)
        assert_equal(post({'Origin': BASE, 'Sec-Fetch-Site': 'same-origin'}), 200)
        assert_equal(post({}), 200)
    test('cross-site POSTs are rejected, same-origin and header-less ones pass', cross_site_writes_blocked)

    def bulk_rejects_bad_bodies():
        for body in ({'action': 'delete', 'ids': [1]}, {'action': 'export', 'ids': [{'a': 1}]},
                     {'action': 'tag', 'ids': [bulk_contact_id], 'tag': None}, {'action': 'untag', 'ids': [bulk_contact_id], 'tag': 5}):
            assert_equal((body, status_of('POST', '/api/v1/bulk', body)), (body, 400))
    test('POST /api/v1/bulk rejects ids and tags that are not text with a 400', bulk_rejects_bad_bodies)

    def bulk_untag():
        request('POST', '/api/v1/bulk', {'action': 'untag', 'ids': [bulk_contact_id], 'tag': 'bulk-test'})
        assert_equal([c['tags'] for c in request('GET', '/api/v1/contacts') if c['id'] == bulk_contact_id], [[]])
    test('POST /api/v1/bulk untag works', bulk_untag)

    def bulk_delete():
        result = request('POST', '/api/v1/bulk', {'action': 'delete', 'ids': [bulk_contact_id, 'no-such-contact']})
        assert_equal(result['status'], 'ok')
        assert_equal(result['deleted'], 1)
    test('POST /api/v1/bulk delete works', bulk_delete)


    # ── 8. Sign-up throttling ─────────────────────────────────────────
    print('[Sign-up throttling]')

    def signup_status(email):
        req = urllib.request.Request(
            BASE + '/api/v1/auth/signup',
            data=json.dumps({'email': email, 'password': 'correct-horse-battery'}).encode(),
            headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code

    def signups_are_throttled_per_ip():
        # Earlier tests already created a few accounts from this address, so the limit must
        # arrive within this many tries rather than at an exact count.
        for i in range(15):
            code = signup_status(f'signup-throttle-{run_id}-{i}@example.test')
            if code == 429:
                return
            assert_equal(code, 201)
        raise AssertionError('15 sign-ups from one address and never a 429')
    test('sign-ups are throttled per client IP', signups_are_throttled_per_ip)

    # ── 9. Security headers ───────────────────────────────────────────
    print('[Security headers]')

    def headers_of(path):
        with urllib.request.urlopen(BASE + path, timeout=10) as resp:
            return resp.headers

    def security_headers_present():
        headers = headers_of('/')
        missing = [n for n in ('Content-Security-Policy', 'X-Content-Type-Options',
                               'X-Frame-Options', 'Referrer-Policy', 'Permissions-Policy')
                   if not headers.get(n)]
        assert not missing, f'missing {missing}'
    test('GET / sends the security headers', security_headers_present)

    def csp_is_strict():
        csp = headers_of('/').get('Content-Security-Policy', '')
        assert_in("default-src 'self'", csp)
        assert_in("script-src 'self'", csp)
        assert_in("frame-ancestors 'none'", csp)
        assert 'unsafe-inline' not in csp, csp
    test('CSP is strict: no inline script, no framing', csp_is_strict)

    def api_responses_are_nosniff():
        assert_equal(headers_of('/health').get('X-Content-Type-Options'), 'nosniff')
        assert_equal(headers_of('/api/v1/auth/me').get('X-Frame-Options'), 'DENY')
    test('API responses carry the same headers', api_responses_are_nosniff)

    def hsts_only_over_tls():
        # The stack is plain HTTP, so HSTS must be absent; over HTTPS it must be present.
        # BASE_URL is configurable, so the assertion has to follow the scheme in use.
        hsts = headers_of('/').get('Strict-Transport-Security')
        if BASE.startswith('https://'):
            assert hsts and 'max-age' in hsts, f'expected HSTS over TLS, got {hsts!r}'
        else:
            assert hsts is None, f'HSTS over plain HTTP would be a lie: {hsts!r}'
    test('HSTS appears only over TLS', hsts_only_over_tls)

    # ── 10. Login throttling ──────────────────────────────────────────
    print('[Login throttling]')

    def success_clears_the_ip_counter():
        # Normalise first: a successful sign-in clears the IP counter, which is exactly what
        # keeps this re-runnable against a stack that already ran the suite within the window.
        assert_equal(status_of('POST', '/api/v1/auth/login',
                               {'email': f'smoke-{run_id}@example.test',
                                'password': 'correct-horse-battery'}), 200)
        # Twelve failures across twelve emails touch only the IP key (limit 20)
        for i in range(12):
            assert_equal(status_of('POST', '/api/v1/auth/login',
                                   {'email': f'ip-reset-a-{run_id}-{i}@example.test',
                                    'password': 'wrong-password-here'}), 401)
        # A correct password from the same address must clear the IP counter too
        assert_equal(status_of('POST', '/api/v1/auth/login',
                               {'email': f'smoke-{run_id}@example.test',
                                'password': 'correct-horse-battery'}), 200)
        # 12 more: an uncleared counter would be at 24 here and lock the 5th attempt
        for i in range(12):
            assert_equal(status_of('POST', '/api/v1/auth/login',
                                   {'email': f'ip-reset-b-{run_id}-{i}@example.test',
                                    'password': 'wrong-password-here'}), 401)
    test('a successful sign-in clears the per-IP failure counter', success_clears_the_ip_counter)

    # ── Summary ────────────────────────────────────────────────────────
    total = PASS + FAIL
    print(f'\n{"=" * 44}')
    print(f'Results: {PASS}/{total} passed', end='')
    if FAIL:
        print(f', {FAIL} failed ✗')
        sys.exit(1)
    else:
        print(' — all OK ✓')


# ── Assertion helpers ─────────────────────────────────────────────────
def assert_equal(a, b):
    if a != b:
        raise AssertionError(f'{a!r} != {b!r}')

def assert_in(a, b):
    if a not in b:
        raise AssertionError(f'{a!r} not in {b!r}')

def assert_isinstance(obj, cls):
    if not isinstance(obj, cls):
        raise AssertionError(f'expected {cls.__name__}, got {type(obj).__name__}')

def assert_gt(a, b):
    if not (a > b):
        raise AssertionError(f'{a} <= {b}')


if __name__ == '__main__':
    main()
