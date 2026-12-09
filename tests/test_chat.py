"""The launcher chat: ready-made phrases, nicknames, colours and LAN game announcements."""
import asyncio
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import time
import unittest

from aiohttp.test_utils import AioHTTPTestCase

from server.app import STATE, create_app
from server.chat import COLORS, HISTORY, PHRASE_IDS, PHRASES, Chat, clean_text, next_week, week_of
from server.names import RULES, clean_name

# Monday 30 November 2026, 00:00 in Moscow: a week of the chat history starts.
MONDAY = datetime(2026, 11, 30, tzinfo=timezone(timedelta(hours=3))).timestamp()


class ChatTests(AioHTTPTestCase):
    async def get_application(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.sockets = []
        app = create_app(game_dir=root/'game', maps_dir=root/'maps', runtime_dir=root/'runtime',
                         issues_dir='', activity_dir=str(root/'activity'), admin_password_hash='')
        self.now = [0.0]
        app[STATE]['chat'].clock = lambda: self.now[0]
        return app

    async def asyncTearDown(self):
        await asyncio.gather(*(s.close() for s in self.sockets))
        await super().asyncTearDown()
        self.temp.cleanup()

    async def page(self, path='/api/chat'):
        socket = await self.client.ws_connect(path)
        self.sockets.append(socket)
        welcome = await socket.receive_json(timeout=2)
        self.assertEqual(welcome['type'], 'welcome')
        return socket, welcome

    async def test_phrases_reach_every_page_with_name_and_colour(self):
        first, welcome = await self.page()
        self.assertEqual(welcome['colors'], list(COLORS))
        self.assertEqual(welcome['nameLength'], 15)
        self.assertEqual(welcome['messages'], [])
        self.assertIn('created_game', PHRASE_IDS)
        second, _ = await self.page()
        await first.send_json({'type': 'say', 'phrase': 'hello', 'name': 'Alexey', 'color': 'teal'})
        for socket in (first, second):
            message = (await socket.receive_json(timeout=2))['message']
            self.assertEqual({key: message[key] for key in ('kind', 'name', 'color', 'phrase')},
                             {'kind': 'phrase', 'name': 'Alexey', 'color': 'teal', 'phrase': 'hello'})
        # A page opened later gets the recent messages first.
        _, later = await self.page()
        self.assertEqual([m['phrase'] for m in later['messages']], ['hello'])

    async def test_free_text_and_bad_identities_are_refused(self):
        page, _ = await self.page()
        for data in ({'type': 'say', 'phrase': 'Hello from me', 'name': 'A', 'color': 'red'},
                     {'type': 'say', 'text': 'hi', 'name': 'A', 'color': 'red'},
                     {'type': 'say', 'phrase': 'hello', 'name': '|cffff0000Red', 'color': 'red'},
                     {'type': 'say', 'phrase': 'hello', 'name': 'x' * 16, 'color': 'red'},
                     {'type': 'say', 'phrase': 'hello', 'name': 'Ёжик', 'color': 'red'},
                     {'type': 'say', 'phrase': 'hello', 'name': ' Alexey', 'color': 'red'},
                     {'type': 'say', 'phrase': 'hello', 'name': 'Player 1', 'color': 'red'},
                     {'type': 'say', 'phrase': 'hello', 'name': 'huilo', 'color': 'red'},
                     {'type': 'say', 'phrase': 'hello', 'name': 'Cyka1', 'color': 'red'},
                     {'type': 'say', 'phrase': 'hello', 'name': '   ', 'color': 'red'},
                     {'type': 'say', 'phrase': 'hello', 'name': 'A​', 'color': 'red'},
                     {'type': 'say', 'phrase': 'hello', 'name': 'A', 'color': '#ff0000'}):
            await page.send_json(data)
            self.assertEqual((await page.receive_json(timeout=2))['type'], 'rejected', data)
        await page.send_str('not json')
        self.assertEqual((await page.receive_json(timeout=2))['type'], 'rejected')

    async def test_repeated_names_are_allowed_and_phrases_are_rate_limited(self):
        first, _ = await self.page()
        second, _ = await self.page()
        await first.send_json({'type': 'say', 'phrase': 'hello', 'name': 'Player', 'color': 'red'})
        await second.send_json({'type': 'say', 'phrase': 'gg', 'name': 'Player', 'color': 'blue'})
        names = []
        for _ in range(2):
            names.append((await first.receive_json(timeout=2))['message']['name'])
        self.assertEqual(names, ['Player', 'Player'])
        await first.send_json({'type': 'say', 'phrase': 'nice', 'name': 'Player', 'color': 'red'})
        self.assertEqual(await first.receive_json(timeout=2), {'type': 'rejected', 'reason': 'rate'})
        self.now[0] += 2.5
        await first.send_json({'type': 'say', 'phrase': 'nice', 'name': 'Player', 'color': 'red'})
        self.assertEqual((await first.receive_json(timeout=2))['message']['phrase'], 'nice')

    async def test_only_games_in_public_lobbies_are_announced(self):
        page, _ = await self.page()
        game = {'type': 'game', 'name': 'Host', 'color': 'yellow', 'game': 'Игра (Host)', 'map': '(2)EchoIsles'}
        await page.send_json({**game, 'token': 'made-up'})
        self.assertEqual((await page.receive_json(timeout=2))['type'], 'rejected', 'a page without a lobby')
        seat = await self.client.ws_connect('/api/relay/auto')
        self.sockets.append(seat)
        welcome = await seat.receive_json(timeout=2)
        await page.send_json({**game, 'token': welcome['presenceToken']})
        message = (await page.receive_json(timeout=2))['message']
        self.assertEqual(message['kind'], 'game')
        self.assertEqual(message['lobby'], {'id': 'shared-1', 'shared': 1})
        self.assertEqual((message['game'], message['map'], message['name']), ('Игра (Host)', '(2)EchoIsles', 'Host'))
        await page.send_json({**game, 'token': welcome['presenceToken']})
        self.assertEqual(await page.receive_json(timeout=2), {'type': 'rejected', 'reason': 'rate'})
        # Games in a lobby that a player created, or behind a room code, stay out of the chat.
        self.now[0] += 30
        created = await (await self.client.post('/api/lobbies', json={'name': 'Вечерняя игра'})).json()
        for route in ('/api/relay/' + created['id'] + '?lobby=1', '/api/relay/secret-room-code'):
            seat = await self.client.ws_connect(route)
            self.sockets.append(seat)
            token = (await seat.receive_json(timeout=2))['presenceToken']
            await page.send_json({**game, 'token': token})
            self.assertEqual(await page.receive_json(timeout=2), {'type': 'rejected'}, route)
        # A game or map name with swearing (the game's name is typed in the game) is not announced.
        for bad in ({'game': 'Игра (Хуйло)'}, {'game': 'cyka blyat'}, {'map': 'Pizdec TD'}):
            await page.send_json({**game, **bad, 'token': welcome['presenceToken']})
            self.assertEqual(await page.receive_json(timeout=2), {'type': 'rejected'}, bad)
        self.assertEqual(sum(message['kind'] == 'game' for message in (await self.page())[1]['messages']), 1)

    async def test_a_new_week_clears_the_history_in_open_pages(self):
        chat = self.app[STATE]['chat']
        self.assertEqual(chat.path, Path(self.temp.name) / 'chat' / 'chat.json')
        wall = [MONDAY - 600]
        chat.wall, chat.week = lambda: wall[0], week_of(MONDAY - 600)
        page, _ = await self.page()
        await page.send_json({'type': 'say', 'phrase': 'hello', 'name': 'Alexey', 'color': 'teal'})
        self.assertEqual((await page.receive_json(timeout=2))['message']['phrase'], 'hello')
        wall[0] = MONDAY + 1
        await chat.renew()
        cleared = await page.receive_json(timeout=2)
        self.assertEqual((cleared['type'], cleared['messages']), ('welcome', []))
        self.assertEqual((await self.page())[1]['messages'], [])
        # The weekly timer does it at the boundary, without a message or a new page.
        self.now[0] += 3
        await page.send_json({'type': 'say', 'phrase': 'gg', 'name': 'Alexey', 'color': 'teal'})
        self.assertEqual((await page.receive_json(timeout=2))['message']['phrase'], 'gg')
        offset = next_week(MONDAY + 1) - 0.2 - time.time()
        chat.wall = lambda: time.time() + offset
        timer = asyncio.create_task(chat.weekly())
        try:
            cleared = await page.receive_json(timeout=5)
            self.assertEqual((cleared['type'], cleared['messages']), ('welcome', []))
        finally:
            timer.cancel()

    async def announce(self, page):
        """A hosted game announced in public lobby 1; returns the host's relay socket and the message."""
        seat = await self.client.ws_connect('/api/relay/auto')
        self.sockets.append(seat)
        token = (await seat.receive_json(timeout=2))['presenceToken']
        self.now[0] += 30
        await page.send_json({'type': 'game', 'name': 'Host', 'color': 'yellow', 'game': 'Игра (Host)',
                              'map': 'Echo Isles', 'token': token})
        return seat, (await page.receive_json(timeout=2))['message']

    async def test_an_announcement_goes_when_its_game_can_no_longer_be_joined(self):
        page, _ = await self.page()
        other, _ = await self.page()
        await page.send_json({'type': 'say', 'phrase': 'hello', 'name': 'Alexey', 'color': 'teal'})
        hello = (await page.receive_json(timeout=2))['message']
        await other.receive_json(timeout=2)
        # The game started or was cancelled: Warcraft broadcasts W3GS_DECREATEGAME from the game port.
        decreate = b'\xf7\x33\x08\x00' + (7).to_bytes(4, 'little')
        header = lambda kind, size, number=0, src=6112, dst=6112: (0x31535743).to_bytes(4, 'little') + bytes([kind, 0]) + \
            src.to_bytes(2, 'little') + dst.to_bytes(2, 'little') + size.to_bytes(2, 'little') + number.to_bytes(4, 'little')
        for end in (bytes([0]) + header(1, 8) + decreate,          # DECREATEGAME
                    bytes([255]) + header(9, 0, 1, dst=0),         # the host's match is running
                    bytes([0]) + header(8, 0, src=0, dst=0),       # GONE: the game session ended
                    None):                                         # the host left the lobby
            seat, game = await self.announce(page)
            self.assertEqual((await other.receive_json(timeout=2))['message']['id'], game['id'])
            # A refresh of the game list changes nothing.
            await seat.send_bytes(bytes([0]) + header(1, 16) + b'\xf7\x32\x10\x00' + bytes(12))
            if end is None:
                await seat.close()
            else:
                await seat.send_bytes(end)
            for socket in (page, other):
                self.assertEqual(await socket.receive_json(timeout=2), {'type': 'remove', 'ids': [game['id']]}, end)
            self.assertEqual([message['id'] for message in (await self.page())[1]['messages']], [hello['id']])
        # An announcement whose host has already left is not published.
        seat = await self.client.ws_connect('/api/relay/auto')
        token = (await seat.receive_json(timeout=2))['presenceToken']
        self.now[0] += 30
        chat = self.app[STATE]['chat']
        await chat.publish({'kind': 'game', 'name': 'Host', 'color': 'red', 'game': 'Late', 'map': 'Echo Isles',
                            'lobby': {'id': 'shared-1', 'shared': 1}}, self.app[STATE]['relay'].presence_tokens[token])
        self.assertEqual(len(chat.history), 2)
        await seat.close()
        await asyncio.sleep(.1)
        self.assertEqual([message['id'] for message in chat.history], [hello['id']])

    async def test_the_page_gets_the_nickname_rules(self):
        response = await self.client.get('/api/names')
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), RULES)
        self.assertEqual(response.headers['Cache-Control'], 'no-cache')

    async def test_other_origins_cannot_connect(self):
        with self.assertRaises(Exception):
            await self.client.ws_connect('/api/chat', headers={'Origin': 'https://other.example'})

    def test_phrase_catalogue_is_complete_in_both_languages(self):
        ids = [phrase['id'] for group in PHRASES['groups'] for phrase in group['phrases']]
        self.assertEqual(len(ids), len(set(ids)))
        for group in PHRASES['groups']:
            self.assertTrue(group['ru'] and group['en'])
            for phrase in group['phrases']:
                self.assertTrue(phrase['ru'].strip() and phrase['en'].strip(), phrase)
                self.assertLessEqual(max(len(phrase['ru']), len(phrase['en'])), 60, phrase)
        self.assertEqual(clean_text(' Ёжик ', 15), 'Ёжик')
        self.assertIsNone(clean_text('a\nb', 15))
        # Warcraft's limit is 15 bytes; nicknames are Latin letters and digits.
        self.assertEqual(clean_name('Player6067WebPl'), 'Player6067WebPl')
        self.assertIsNone(clean_name('Player6067WebPl1'))
        self.assertIsNone(clean_name('Алексей1'))


class ChatHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.now = [MONDAY + 3600]

    def chat(self):
        return Chat(directory=self.directory, wall=lambda: self.now[0], save_delay=0)

    def test_the_week_starts_on_monday_in_moscow(self):
        self.assertEqual(week_of(MONDAY - 1), date(2026, 11, 23))
        self.assertEqual(week_of(MONDAY), date(2026, 11, 30))
        self.assertEqual(next_week(MONDAY - 1), MONDAY)
        self.assertEqual(next_week(MONDAY), MONDAY + 7 * 86400)
        # Sunday 21:00 UTC is already Monday in Moscow.
        self.assertEqual(week_of(datetime(2026, 11, 29, 21, tzinfo=timezone.utc).timestamp()), date(2026, 11, 30))

    async def test_the_last_50_messages_are_kept_across_a_restart(self):
        chat = self.chat()
        for number in range(HISTORY + 5):
            await chat.publish({'kind': 'phrase', 'name': f'P{number}', 'color': 'red', 'phrase': 'hello'})
        messages = chat.welcome()['messages']
        self.assertEqual((HISTORY, len(messages), messages[0]['name'], messages[0]['id']), (50, 50, 'P5', 6))
        await chat.flush()
        again = self.chat()
        self.assertEqual(again.welcome()['messages'], messages)
        await again.publish({'kind': 'phrase', 'name': 'Next', 'color': 'blue', 'phrase': 'gg'})
        self.assertEqual(again.welcome()['messages'][-1]['id'], 56)
        await again.flush()

    async def test_stored_messages_are_checked_again(self):
        week = week_of(self.now[0]).isoformat()
        base = {'time': 1, 'kind': 'phrase', 'name': 'Alexey', 'color': 'teal', 'phrase': 'hello'}
        game = {'time': 2, 'kind': 'game', 'name': 'Host', 'color': 'red', 'game': 'Игра (Host)', 'map': 'Echo Isles',
                'lobby': {'id': 'shared-1', 'shared': 1}}
        stored = [{**base, 'id': 1}, {**base, 'id': 2, 'phrase': 'nostalgia'}, {**base, 'id': 3, 'name': 'huilo'},
                  {**base, 'id': 4, 'color': '#fff'}, {**game, 'id': 5}, {**game, 'id': 6, 'game': 'cyka blyat'},
                  {**game, 'id': 7, 'lobby': {'id': 'secret', 'shared': 0}}, 'junk', {**base, 'id': 'x'}]
        (self.directory / 'chat.json').write_text(json.dumps({'week': week, 'nextId': 8, 'messages': stored}))
        chat = self.chat()
        # Game announcements are not restored: a restart closed every LAN game.
        self.assertEqual([message['id'] for message in chat.welcome()['messages']], [1])
        self.assertEqual(chat.welcome()['messages'][0], {**base, 'id': 1})
        self.assertEqual(chat.next_id, 8)
        self.assertNotIn('nostalgia', PHRASE_IDS)  # the "About the site" phrases were removed

    async def test_last_weeks_history_is_not_restored_and_is_erased(self):
        stored = [{'id': 1, 'time': 1, 'kind': 'phrase', 'name': 'Old', 'color': 'teal', 'phrase': 'hello'}]
        path = self.directory / 'chat.json'
        path.write_text(json.dumps({'week': week_of(MONDAY - 1).isoformat(), 'nextId': 2, 'messages': stored}))
        chat = self.chat()
        self.assertEqual(chat.welcome()['messages'], [])
        lifecycle = chat.lifecycle(None)
        await anext(lifecycle)
        with self.assertRaises(StopAsyncIteration):
            await anext(lifecycle)
        self.assertEqual(json.loads(path.read_text()), {'week': '2026-11-30', 'nextId': 2, 'messages': []})

    async def test_the_chat_works_when_the_history_cannot_be_saved(self):
        (self.directory / 'chat').write_text('a file, not a directory')
        with self.assertLogs('server.chat', 'WARNING'):
            chat = Chat(directory=self.directory / 'chat', wall=lambda: self.now[0], save_delay=0)
            await chat.publish({'kind': 'phrase', 'name': 'Alexey', 'color': 'teal', 'phrase': 'hello'})
            await chat.flush()
        self.assertEqual(len(chat.welcome()['messages']), 1)
        memory = Chat(wall=lambda: self.now[0])
        await memory.publish({'kind': 'phrase', 'name': 'Alexey', 'color': 'teal', 'phrase': 'hello'})
        self.assertIsNone(memory.path)
        self.assertIsNone(memory.saving)
