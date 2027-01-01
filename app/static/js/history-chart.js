/* Consumption line with repairs, services and expenses placed on it.
 *
 * Reads its data from the JSON script next to the canvas. The x axis is a
 * plain linear axis over timestamps, so no Chart.js date adapter is needed.
 * Tapping a point, or choosing it with the arrow keys, shows it in the panel
 * under the chart, which works on a phone where a tooltip would be covered by
 * the finger. Repairs and services sit on the line; the other expenses, which
 * are far more frequent, run along the bottom so they do not bury them.
 */
(function () {
    'use strict';
    var DAY = 86400000;

    function time(iso) {
        var p = iso.split('-');
        return Date.UTC(+p[0], +p[1] - 1, +p[2]);
    }

    // Consumption at a date, read off the straight line between fill-ups and
    // held level before the first and after the last.
    function valueAt(points, x) {
        if (!points.length) return null;
        if (x <= points[0].x) return points[0].y;
        for (var i = 1; i < points.length; i++) {
            var a = points[i - 1], b = points[i];
            if (x <= b.x) return b.x === a.x ? b.y : a.y + (b.y - a.y) * (x - a.x) / (b.x - a.x);
        }
        return points[points.length - 1].y;
    }

    function init(root) {
        var data = JSON.parse(root.querySelector('script[type="application/json"]').textContent);
        var text = data.labels;
        var canvas = root.querySelector('canvas');
        var detail = root.querySelector('[data-history-detail]');
        var css = getComputedStyle(root);
        var lang = document.documentElement.lang || undefined;
        var token = function (name) { return css.getPropertyValue(name).trim(); };
        var day = new Intl.DateTimeFormat(lang, { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
        var month = new Intl.DateTimeFormat(lang, { month: 'short', year: '2-digit', timeZone: 'UTC' });
        var number = new Intl.NumberFormat(lang, { maximumFractionDigits: 2 });

        var lines = {};
        data.consumption.forEach(function (p) {
            var line = lines[p.fuel_type] || (lines[p.fuel_type] = { label: p.fuel_type_label, points: [] });
            line.points.push({ x: time(p.date), y: p.value, item: p });
        });
        var fuels = Object.keys(lines);
        // Events sit on the fuel with the most readings.
        var main = fuels.slice().sort(function (a, b) { return lines[b].points.length - lines[a].points.length; })[0];
        var base = main ? lines[main].points : [];
        var lineColours = ['--ds-accent', '--ds-text-muted', '--ds-text'];

        var datasets = fuels.map(function (fuel, i) {
            var colour = token(lineColours[i % lineColours.length]);
            return {
                type: 'line', yAxisID: 'y', order: 2, tension: 0, pointRadius: 2, borderWidth: 2,
                label: fuels.length > 1 ? text.consumption + ' · ' + lines[fuel].label : text.consumption,
                data: lines[fuel].points, borderColor: colour, backgroundColor: colour
            };
        });
        // Heights on the hidden 0-1 axis, for events that are not on the line.
        var lane = { repairs: 0.6, maintenance: 0.4, other: 0.03 };
        [['repairs', '--ds-danger', 'triangle'], ['maintenance', '--ds-success', 'circle'],
         ['other', '--ds-warning', 'rect']].forEach(function (kind) {
            var points = data.events.filter(function (e) { return e.kind === kind[0]; }).map(function (e) {
                var x = time(e.date), y = kind[0] === 'other' ? null : valueAt(base, x);
                return { x: x, y: y === null ? lane[kind[0]] : y, item: e };
            });
            if (!points.length) return;
            var minor = kind[0] === 'other';
            datasets.push({
                yAxisID: minor || !base.length ? 'lane' : 'y',
                type: 'scatter', order: minor ? 3 : 1, label: text[kind[0]], data: points, pointStyle: kind[2],
                pointRadius: minor ? 4 : 8, pointHoverRadius: minor ? 6 : 10, pointHitRadius: minor ? 10 : 14,
                borderWidth: minor ? 0 : 2,
                backgroundColor: token(kind[1]), borderColor: token('--ds-surface'),
                pointHoverBackgroundColor: token(kind[1])
            });
        });

        function facts(item) {
            var out = [day.format(time(item.date))];
            if (item.value !== undefined) out.push(number.format(item.value) + ' ' + data.consumption_unit);
            if (item.cost !== null && item.cost !== undefined) out.push(number.format(item.cost) + ' ' + data.currency);
            if (item.odometer) out.push(number.format(item.odometer) + ' ' + data.odometer_unit);
            if (item.vendor) out.push(item.vendor);
            return out.join(' · ');
        }

        function show(items) {
            detail.textContent = '';
            items.forEach(function (item) {
                var row = document.createElement('div');
                row.className = 'history-detail__item';
                [['strong', item.title || item.fuel_type_label], ['span', facts(item)], ['span', item.notes]].forEach(function (part) {
                    if (!part[1]) return;
                    var el = document.createElement(part[0]);
                    el.textContent = part[1];
                    row.appendChild(el);
                });
                detail.appendChild(row);
            });
        }

        var all = datasets.reduce(function (xs, d) { return xs.concat(d.data.map(function (p) { return p.x; })); }, []);
        var last = Math.max.apply(null, all), first = Math.min.apply(null, all);

        function range(months) {
            var from = first;
            if (months) {
                var d = new Date(last);
                from = Math.max(first, Date.UTC(d.getUTCFullYear(), d.getUTCMonth() - months, d.getUTCDate()));
            }
            var pad = Math.max((last - from) * 0.03, 3 * DAY);
            return { min: from - pad, max: last + pad };
        }

        var start = range(12);
        var chart = new Chart(canvas, {
            type: 'line',
            data: { datasets: datasets },
            options: {
                responsive: true, maintainAspectRatio: false, parsing: false,
                interaction: { mode: 'nearest', intersect: true },
                onClick: function (event, hits) {
                    if (hits.length) {
                        show(hits.map(function (h) { return datasets[h.datasetIndex].data[h.index].item; }));
                    }
                },
                plugins: {
                    legend: { position: 'bottom', labels: { pointStyle: false } },
                    tooltip: { callbacks: {
                        title: function (hits) { return hits.length ? hits[0].raw.item.title || hits[0].dataset.label : ''; },
                        label: function (hit) { return facts(hit.raw.item); }
                    } }
                },
                scales: {
                    x: {
                        type: 'linear', min: start.min, max: start.max, grid: { display: false },
                        ticks: { maxTicksLimit: 6, maxRotation: 0, callback: function (v) { return month.format(v); } }
                    },
                    lane: { display: false, min: 0, max: 1 },
                    y: {
                        display: base.length > 0, grace: '15%',
                        title: { display: true, text: data.consumption_unit }
                    }
                }
            }
        });

        root.querySelectorAll('[data-history-months]').forEach(function (button) {
            button.addEventListener('click', function () {
                root.querySelectorAll('[data-history-months]').forEach(function (b) {
                    b.setAttribute('aria-pressed', String(b === button));
                });
                Object.assign(chart.options.scales.x, range(+button.dataset.historyMonths));
                chart.update();
            });
        });

        // Arrow keys walk through the events that are in view, in date order.
        var current = -1;
        canvas.addEventListener('keydown', function (event) {
            var step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
            if (!step) return;
            event.preventDefault();
            var x = chart.options.scales.x;
            var stops = [];
            datasets.forEach(function (d, di) {
                if (d.type !== 'scatter' || !chart.isDatasetVisible(di)) return;
                d.data.forEach(function (p, i) {
                    if (p.x >= x.min && p.x <= x.max) stops.push({ datasetIndex: di, index: i, x: p.x, item: p.item });
                });
            });
            if (!stops.length) return;
            stops.sort(function (a, b) { return a.x - b.x; });
            current = Math.max(0, Math.min(stops.length - 1, current + step));
            chart.setActiveElements([stops[current]]);
            chart.update('none');
            show([stops[current].item]);
        });
    }

    document.addEventListener('DOMContentLoaded', function () {
        if (window.Chart) document.querySelectorAll('[data-history-chart]').forEach(init);
    });
})();
