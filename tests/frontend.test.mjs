import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');
const between = (source, start, end) => {
    const from = source.indexOf(start);
    const to = source.indexOf(end, from);
    assert.ok(from >= 0 && to > from, `Extraction impossible : ${start}`);
    return source.slice(from, to);
};

const recoverSource = read('static/js/recover.js').split('const forgotForm')[0];
function readRecoveredToken(location) {
    const calls = [];
    const context = {
        location,
        history: { replaceState: (...args) => calls.push(args) },
        URLSearchParams,
    };
    vm.createContext(context);
    vm.runInContext(`${recoverSource}\nglobalThis.parsedToken = token;`, context);
    return { token: context.parsedToken, calls };
}

test('le jeton du fragment est lu puis retiré de l’adresse', () => {
    const result = readRecoveredToken({ hash: '#token=nouveau', search: '', pathname: '/reset' });
    assert.equal(result.token, 'nouveau');
    assert.deepEqual(result.calls, [[null, '', '/reset']]);
});

test('les anciens liens avec query string restent acceptés', () => {
    const result = readRecoveredToken({ hash: '', search: '?token=ancien', pathname: '/verify' });
    assert.equal(result.token, 'ancien');
    assert.equal(result.calls.length, 1);
});

test('un lien sans jeton ne modifie pas l’historique', () => {
    const result = readRecoveredToken({ hash: '', search: '', pathname: '/reset' });
    assert.equal(result.token, '');
    assert.equal(result.calls.length, 0);
});

const shiftCalendarSource = between(read('static/js/stats.js'), 'function shiftCalendar(step)', '/* ---------- Rendu ---------- */');
test('le calendrier ignore les flèches pendant le chargement', () => {
    const context = {
        events: null,
        calMonth: 0,
        calYear: 2026,
        isMobile: () => { throw new Error('ne doit pas être appelé'); },
        renderCalendar: () => { throw new Error('ne doit pas être appelé'); },
    };
    vm.createContext(context);
    vm.runInContext(shiftCalendarSource, context);
    assert.doesNotThrow(() => vm.runInContext('shiftCalendar(1)', context));
    assert.equal(context.calYear, 2026);

    context.events = { contracts: [], payments: [], rights: [] };
    context.isMobile = () => false;
    context.renderCalendar = () => { context.rendered = (context.rendered || 0) + 1; };
    vm.runInContext('shiftCalendar(1)', context);
    assert.equal(context.calYear, 2027);
    assert.equal(context.rendered, 1);
});

const checkNetSource = between(
    read('static/js/dashboard.js'), 'function checkNet()', 'function checkWarnings()');
test('un net supérieur au brut affiche un avertissement sans bloquer', () => {
    const box = { hidden: true, textContent: '' };
    const context = {
        form: { elements: { gross: { valueAsNumber: 1000 }, net: { valueAsNumber: 1200 } } },
        $: () => box,
    };
    vm.createContext(context);
    vm.runInContext(checkNetSource, context);
    vm.runInContext('checkNet()', context);
    assert.equal(box.hidden, false);
    assert.match(box.textContent, /rattrapage de paie/);
    assert.match(box.textContent, /enregistrement reste possible/);

    for (const value of [900, 1000, Number.NaN]) {
        context.form.elements.net.valueAsNumber = value;
        vm.runInContext('checkNet()', context);
        assert.equal(box.hidden, true);
        assert.equal(box.textContent, '');
    }
});

const completeContractsSource = between(
    read('static/js/pdf-import.js'), 'async function completeContracts(todo)', 'async function runBulk()');
test('un échec de PUT passe la ligne en update-failed', async () => {
    const row = {
        state: 'done', choice: '1', replace: false, message: 'PDF joint',
        doc: { document: 'aem' },
        matches: [{ id: 1, fill: { hours: 20 }, diff: {} }],
    };
    const context = {
        row,
        contracts: [{ id: 1 }],
        selectedMatch: (r) => r.matches[0],
        diffValues: () => ({}),
        contractPayload: () => ({ hours: 10 }),
        api: async () => { throw new Error('réseau coupé'); },
        $: () => ({ checked: true }),
    };
    vm.createContext(context);
    vm.runInContext(completeContractsSource, context);
    await vm.runInContext('completeContracts([row])', context);
    assert.equal(row.state, 'update-failed');
    assert.match(row.message, /PDF joint/);
});

const runBulkSource = between(
    read('static/js/pdf-import.js'), 'async function runBulk()', "$('#bulk-run').onclick");
test('une nouvelle tentative de mise à jour ne renvoie pas le PDF', async () => {
    const row = {
        state: 'update-failed', choice: '1', message: 'échec', matches: [],
        doc: { document: 'aem', end_date: '2026-01-02' },
    };
    const context = {
        row,
        bulkBusy: false,
        bulkRows: [row],
        attachments: 0,
        completions: 0,
        loads: 0,
        setBulkBusy: () => {},
        $: () => ({ textContent: '' }),
        createContracts: async () => {},
        attachRow: async () => { context.attachments += 1; },
        completeContracts: async () => { context.completions += 1; row.state = 'done'; },
        renderRow: () => {},
        toggled: new Set(),
        selectedMatch: () => null,
        load: () => { context.loads += 1; },
    };
    vm.createContext(context);
    vm.runInContext(runBulkSource, context);
    await vm.runInContext('runBulk()', context);
    assert.equal(context.attachments, 0);
    assert.equal(context.completions, 1);
    assert.equal(context.loads, 1);
    assert.equal(row.state, 'done');
});
