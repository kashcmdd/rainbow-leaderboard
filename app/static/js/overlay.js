(function () {
    'use strict';

    var root = document.getElementById('overlayRoot');
    if (!root) return;

    var kind = root.dataset.kind || 'leaderboard';
    var format = root.dataset.format || '1v1';
    var limit = parseInt(root.dataset.limit || '10', 10) || 10;
    var seasonId = root.dataset.seasonId || '';
    var refreshSeconds = parseInt(document.body.dataset.refresh || '15', 10) || 15;
    var refreshMs = Math.max(3, refreshSeconds) * 1000;
    var token = new URLSearchParams(window.location.search).get('token') || '';

    var bodyEl = document.getElementById('overlayBody');
    var metaEl = document.getElementById('overlayMeta');
    var footEl = document.getElementById('overlayFoot');
    var statusEl = document.getElementById('overlayStatus');

    var loading = false;
    var hasData = false;

    function make(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function clear(node) {
        while (node.firstChild) node.removeChild(node.firstChild);
    }

    function setStatus(state, text) {
        statusEl.dataset.state = state;
        statusEl.textContent = text;
    }

    function setMeta(text) {
        metaEl.textContent = text || '';
        metaEl.title = text || '';
    }

    function formatPct(value) {
        var num = Number(value);
        if (!isFinite(num)) return '0%';
        return Math.round(num * 100) + '%';
    }

    function formatDate(iso) {
        if (!iso) return '';
        var d = new Date(iso);
        if (isNaN(d.getTime())) return '';
        return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
    }

    function formatDateTime(iso) {
        if (!iso) return '';
        var d = new Date(iso);
        if (isNaN(d.getTime())) return '';
        return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
    }

    function formatClock() {
        var d = new Date();
        return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    }

    function apiUrl() {
        var params = new URLSearchParams();
        if (kind === 'leaderboard' || kind === 'live') {
            params.set('format', format);
            params.set('limit', String(limit));
        } else {
            params.set('limit', String(limit));
            params.set('format', '1v1');
            if (seasonId) params.set('season_id', seasonId);
        }
        if (token) params.set('token', token);
        var base = kind === 'leaderboard'
            ? '/api/overlay/leaderboard'
            : kind === 'live'
                ? '/api/overlay/live'
                : '/api/overlay/season';
        return base + '?' + params.toString();
    }

    function emptyState(message) {
        return make('div', 'ov-empty', message);
    }

    function renderBoard(entries, emptyMessage) {
        var panel = make('section', 'ov-panel ov-board-panel');
        if (!entries || !entries.length) {
            panel.appendChild(emptyState(emptyMessage));
            return panel;
        }
        entries.forEach(function (entry, index) {
            var rank = Number(entry.rank) || index + 1;
            var row = make('div', 'ov-row' + (rank <= 3 ? ' ov-row-top' + rank : ''));
            row.dataset.rank = String(rank);

            row.appendChild(make('span', 'ov-rank', String(rank)));

            var main = make('div', 'ov-main');
            var titleRow = make('div', 'ov-title-row');
            titleRow.appendChild(make('span', 'ov-name', entry.name || 'Unknown'));
            if (entry.rank_title) {
                var chip = make('span', 'ov-chip', entry.rank_title);
                if (entry.rank_color) chip.style.setProperty('--rank-color', String(entry.rank_color));
                titleRow.appendChild(chip);
            }
            main.appendChild(titleRow);

            var wins = Number(entry.wins) || 0;
            var losses = Number(entry.losses) || 0;
            var played = Number(entry.matches_played);
            if (!isFinite(played)) played = wins + losses;
            var record = played + (played === 1 ? ' match' : ' matches') + ' · ' + wins + 'W–' + losses + 'L';
            if (played > 0) record += ' · ' + formatPct(entry.win_rate) + ' WR';
            main.appendChild(make('div', 'ov-record', record));
            row.appendChild(main);

            var eloWrap = make('div', 'ov-elo-wrap');
            eloWrap.appendChild(make('span', 'ov-elo', String(entry.elo != null ? entry.elo : 0)));
            eloWrap.appendChild(make('span', 'ov-elo-label', 'ELO'));
            row.appendChild(eloWrap);
            panel.appendChild(row);
        });
        return panel;
    }

    function sectionHead(title, note) {
        var head = make('div', 'ov-section-head');
        head.appendChild(make('h2', 'ov-section-title', title));
        if (note) head.appendChild(make('span', 'ov-section-note', note));
        return head;
    }

    function renderLeaderboard(data) {
        setMeta(format.toUpperCase() + ' standings');
        clear(bodyEl);
        bodyEl.appendChild(renderBoard(data.entries, 'No ranked players yet.'));
    }

    function renderLive(data) {
        var pending = Number(data.pending_count) || 0;
        setMeta(format.toUpperCase() + ' live' + (pending ? ' · ' + pending + ' pending' : ''));
        clear(bodyEl);

        var latestPanel = make('section', 'ov-panel ov-latest-panel');
        latestPanel.appendChild(sectionHead('Latest result', data.latest_match ? format.toUpperCase() : ''));
        if (!data.latest_match) {
            latestPanel.appendChild(emptyState('No confirmed matches yet.'));
        } else {
            var m = data.latest_match;
            var wrap = make('div', 'ov-latest');
            var teams = make('div', 'ov-latest-teams');
            var a = make('div', 'ov-latest-team ov-latest-team-a' + (m.winner_name === m.team_a_name ? ' is-winner' : ''), m.team_a_name || 'TBD');
            var b = make('div', 'ov-latest-team ov-latest-team-b' + (m.winner_name === m.team_b_name ? ' is-winner' : ''), m.team_b_name || 'TBD');
            var score = make('div', 'ov-latest-score', (m.score_a != null ? m.score_a : 0) + ' – ' + (m.score_b != null ? m.score_b : 0));
            teams.appendChild(a);
            teams.appendChild(score);
            teams.appendChild(b);
            wrap.appendChild(teams);

            var meta = make('div', 'ov-latest-meta');
            meta.appendChild(make('span', 'ov-latest-winner', m.winner_name ? m.winner_name + ' won' : 'Confirmed'));
            var extra = formatDateTime(m.played_at);
            if (m.elo_delta_a != null || m.elo_delta_b != null) {
                var swing = Math.abs(Number(m.elo_delta_a) || 0) + Math.abs(Number(m.elo_delta_b) || 0);
                extra = (extra ? extra + ' · ' : '') + swing + ' ELO swing';
            }
            if (extra) meta.appendChild(make('span', '', extra));
            wrap.appendChild(meta);
            latestPanel.appendChild(wrap);
        }
        if (pending) {
            latestPanel.appendChild(make('div', 'ov-empty', pending + (pending === 1 ? ' result' : ' results') + ' awaiting confirmation'));
        }
        bodyEl.appendChild(latestPanel);

        var queuePanel = make('section', 'ov-panel ov-queue-panel');
        queuePanel.appendChild(sectionHead('Up next', data.queue && data.queue.length ? data.queue.length + ' queued' : ''));
        if (!data.queue || !data.queue.length) {
            queuePanel.appendChild(emptyState('No scheduled tournament matches.'));
        } else {
            data.queue.forEach(function (item) {
                var row = make('div', 'ov-queue-row');
                row.appendChild(make('div', 'ov-queue-kicker', (item.tournament_name || 'Tournament') + ' · ' + (item.round_label || 'Match')));
                var teams = make('div', 'ov-queue-teams');
                teams.appendChild(make('span', '', item.team_a_name || 'TBD'));
                teams.appendChild(make('span', 'ov-vs', 'VS'));
                teams.appendChild(make('span', '', item.team_b_name || 'TBD'));
                row.appendChild(teams);
                queuePanel.appendChild(row);
            });
        }
        bodyEl.appendChild(queuePanel);

        var rest = (data.recent || []).slice(1, 5);
        if (rest.length) {
            var recentPanel = make('section', 'ov-panel ov-recent-panel');
            recentPanel.appendChild(sectionHead('Recent results', ''));
            rest.forEach(function (m) {
                var row = make('div', 'ov-row');
                var main = make('div', 'ov-main');
                var titleRow = make('div', 'ov-title-row');
                titleRow.appendChild(make('span', 'ov-name', (m.team_a_name || 'TBD') + ' ' + (m.score_a != null ? m.score_a : 0) + '–' + (m.score_b != null ? m.score_b : 0) + ' ' + (m.team_b_name || 'TBD')));
                main.appendChild(titleRow);
                main.appendChild(make('div', 'ov-record', (m.winner_name ? m.winner_name + ' won · ' : '') + formatDateTime(m.played_at)));
                row.appendChild(main);
                recentPanel.appendChild(row);
            });
            bodyEl.appendChild(recentPanel);
        }
    }

    function renderSeason(data) {
        clear(bodyEl);
        var season = data.season;
        if (!season) {
            setMeta('Season standings');
            bodyEl.appendChild(emptyState('No season has been started yet.'));
            return;
        }
        setMeta(season.name + ' · ' + season.status);
        var headPanel = make('section', 'ov-panel');
        var head = make('div', 'ov-season-head');
        var title = make('h1', 'ov-season-name');
        title.appendChild(make('span', '', season.name || 'Season'));
        title.appendChild(make('span', 'ov-badge' + (season.status === 'active' ? ' ov-badge-active' : ''), season.status || ''));
        head.appendChild(title);
        var parts = [];
        if (season.start_date) parts.push('Started ' + formatDate(season.start_date));
        if (season.end_date) parts.push((season.status === 'active' ? 'Ends ' : 'Ended ') + formatDate(season.end_date));
        if (parts.length) head.appendChild(make('div', 'ov-season-meta', parts.join(' · ')));
        headPanel.appendChild(head);
        bodyEl.appendChild(headPanel);
        bodyEl.appendChild(renderBoard(data.entries, 'No matches played this season yet.'));
    }

    async function load() {
        if (loading || document.hidden) return;
        loading = true;
        try {
            var headers = { 'Accept': 'application/json' };
            if (token) headers['X-Overlay-Token'] = token;
            var response = await fetch(apiUrl(), { cache: 'no-store', headers: headers });
            if (!response.ok) {
                var err = new Error('HTTP ' + response.status);
                err.status = response.status;
                throw err;
            }
            var data = await response.json();
            if (kind === 'leaderboard') renderLeaderboard(data);
            else if (kind === 'live') renderLive(data);
            else renderSeason(data);
            hasData = true;
            bodyEl.setAttribute('aria-busy', 'false');
            footEl.textContent = 'Updated ' + formatClock();
            setStatus('live', 'live');
        } catch (err) {
            setStatus('error', err && err.status === 401 ? 'token error' : 'reconnecting');
            if (!hasData) {
                clear(bodyEl);
                var message = err && err.status === 401
                    ? 'Overlay token required or invalid.'
                    : 'Waiting for Vantage…';
                bodyEl.appendChild(emptyState(message));
            }
        } finally {
            loading = false;
        }
    }

    load();
    window.setInterval(load, refreshMs);
    document.addEventListener('visibilitychange', function () {
        if (!document.hidden) load();
    });
})();
