const express = require('express');
const fs = require('node:fs');
const path = require('node:path');

const template = fs.readFileSync(path.join(__dirname, 'templates', 'watch.html'), 'utf8');
const tokenPattern = /^[0-9a-f]{64}$/;
const entities = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

function renderPlayer(video) {
    const url = new URL(video.video_url, 'http://localhost');
    const fields = {
        company_name: video.company_name,
        video_url: url.pathname.startsWith('/media/') ? url.pathname : video.video_url,
        mime_type: express.static.mime.lookup(url.pathname),
    };
    return template.replace(/{{ (\w+) }}/g, (_, key) =>
        fields[key].replace(/[&<>"']/g, char => entities[char]));
}

module.exports = function watchRoutes(pool) {
    const router = express.Router();
    const unknown = res => res.status(404).send('Link invalid or unknown');

    router.get('/watch', async (req, res) => {
        const token = req.query.id;
        if (typeof token !== 'string' || !token.trim()) return res.status(400).send('Missing id');
        if (!tokenPattern.test(token)) return unknown(res);
        try {
            const { rows } = await pool.query(
                `SELECT c.company_name, v.video_url
                 FROM companies c JOIN videos v USING (company_name)
                 WHERE c.link_token = $1`,
                [token]
            );
            if (!rows.length) return unknown(res);
            res.set({ 'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer' });
            return res.send(renderPlayer(rows[0]));
        } catch {
            return res.status(500).send('Unable to load video');
        }
    });

    const parseProgress = express.json({ limit: '4kb', type: ['application/json', 'text/plain'] });
    router.post('/watch_progress', parseProgress, async (req, res) => {
        const { token, seconds } = req.body || {};
        if (typeof token !== 'string' || !token.trim()) return res.status(400).send('Missing token');
        if (!Number.isFinite(seconds) || seconds < 0 || seconds > 86400) {
            return res.status(400).send('Invalid seconds');
        }
        if (!tokenPattern.test(token)) return unknown(res);

        try {
            const result = seconds <= 5
                ? await pool.query('SELECT 1 FROM companies WHERE link_token = $1', [token])
                : await pool.query(
                    `UPDATE companies
                     SET video_opened = GREATEST(video_opened, $1), updated_at = NOW()
                     WHERE link_token = $2`,
                    [Math.round(seconds), token]
                );
            if (!result.rowCount) return unknown(res);
            return res.status(200).end();
        } catch {
            return res.status(500).send('Unable to save progress');
        }
    });
    router.use((err, req, res, next) => {
        if (err.status === 400 || err.status === 413) return res.sendStatus(err.status);
        return next(err);
    });
    return router;
};
