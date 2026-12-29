const { test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const express = require('express');
const watchRoutes = require('../watch');

const token = 'a'.repeat(64);
let server, base, query;

before(async () => {
    const app = express();
    app.use(watchRoutes({ query: (...args) => query(...args) }));
    await new Promise(resolve => { server = app.listen(0, '127.0.0.1', resolve); });
    base = 'http://127.0.0.1:' + server.address().port;
});
after(() => server.close());

function report(seconds, id = token) {
    return fetch(base + '/watch_progress', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token: id, seconds }),
    });
}

for (const ext of ['webm', 'mp4']) {
    test('renders escaped company and correct source for ' + ext, async () => {
        query = (sql, params) => {
            assert.match(sql, /JOIN videos/);
            assert.deepEqual(params, [token]);
            return { rows: [{ company_name: 'A & <B>', video_url: 'http://localhost:8000/media/test.' + ext }] };
        };
        const response = await fetch(base + '/watch?id=' + token);
        assert.equal(response.status, 200);
        assert.equal(response.headers.get('referrer-policy'), 'no-referrer');
        const html = await response.text();
        assert.ok(html.includes('A &amp; &lt;B&gt;'));
        assert.ok(html.includes('src="/media/test.' + ext + '" type="video/' + ext + '"'));
        assert.ok(html.includes('<video id="player" controls'));
        assert.ok(html.includes('id="endscreen" hidden'));
        assert.ok(html.includes('https://demo.magento.qaddress.com'));
    });
}

test('missing, numeric and unknown links', async () => {
    query = () => ({ rows: [], rowCount: 0 });
    for (const suffix of ['', '?id=%20', '?id=x&id=y']) {
        assert.equal((await fetch(base + '/watch' + suffix)).status, 400);
    }
    const numeric = await fetch(base + '/watch?id=123');
    const unknown = await fetch(base + '/watch?id=' + token);
    assert.equal(numeric.status, 404);
    assert.equal(unknown.status, 404);
    assert.equal(await numeric.text(), await unknown.text());
    for (const n of [2, 7]) assert.equal((await report(n)).status, 404);
});

test('checks threshold before rounding and uses atomic maximum', async () => {
    const updates = [];
    query = (sql, params) => {
        if (sql.startsWith('UPDATE')) {
            assert.match(sql, /GREATEST\(video_opened, \$1\)/);
            assert.equal(params[1], token);
            updates.push(params[0]);
        } else {
            assert.match(sql, /^SELECT 1/);
            assert.deepEqual(params, [token]);
        }
        return { rowCount: 1 };
    };
    for (const n of [0, 5, 5.01, 12.8, 7]) assert.equal((await report(n)).status, 200);
    assert.deepEqual(updates, [5, 13, 7]);
});

test('invalid reports never reach the database', async () => {
    query = () => { throw Error('unexpected query'); };
    for (const n of [-1, true, '9', null, 86401, undefined]) {
        assert.equal((await report(n)).status, 400);
    }
    assert.equal((await report(7, '')).status, 400);
    assert.equal((await report(7, '123')).status, 404);
    const bad = await fetch(base + '/watch_progress', { method: 'POST', body: '{' });
    assert.equal(bad.status, 400);
    assert.doesNotMatch(await bad.text(), /SyntaxError|node_modules/);
});

test('database errors do not leak internals', async () => {
    query = () => { throw Error('sensitive details'); };
    for (const response of [await fetch(base + '/watch?id=' + token), await report(8)]) {
        assert.equal(response.status, 500);
        assert.doesNotMatch(await response.text(), /sensitive details/);
    }
});
