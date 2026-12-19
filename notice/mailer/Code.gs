/* FORRT reviewer database: notice mailer.
 * Standalone Apps Script project, installed and run as the notice sender account.
 *
 * Reads the notice workbook (created and filled by `scripts/notice.py sync-sheet`):
 *   Settings    Mode, test recipients, deadline, max emails per run, subject,
 *               plain-text body, HTML body
 *   Recipients  name, first_name, email, token, remove_url, edit_url, Sent at,
 *               Last error
 *   Run log     one row per run
 * Subject and plain-text body come from notice/email_template.md, the HTML body
 * from notice/email_template.html; {first_name}, {deadline}, {edit_url} and
 * {remove_url} are filled per recipient.
 *
 * Mode TEST, run by hand, sends one rendered sample (the first test recipient's
 * own row if they are a recipient, else the first row) to the test recipients
 * and stamps nothing; trigger runs in TEST mode do nothing.
 * Mode LIVE sends to every row without "Sent at", within the per-run cap and
 * Flora's daily quota, and stamps each row; an hourly trigger continues until
 * all are sent. Reruns never resend a stamped row.
 */

const CONFIG = {
  workbookId: 'PASTE_WORKBOOK_ID',  // the "id" in notice/workbook.json
  senderName: 'FORRT Reviewer Database',
};

function setupNoticeMailer() {
  const handlers = ScriptApp.getProjectTriggers().map(t => t.getHandlerFunction());
  if (!handlers.includes('runNoticeMailer')) ScriptApp.newTrigger('runNoticeMailer').timeBased().everyHours(1).create();
  console.log('Hourly trigger installed; workbook ' + SpreadsheetApp.openById(CONFIG.workbookId).getUrl());
}

function readSettings_(ss) {
  const values = ss.getSheetByName('Settings').getDataRange().getValues();
  const s = Object.fromEntries(values.slice(1).map(r => [String(r[0]).trim(), r[1]]));
  return {
    mode: String(s['Mode']).trim().toUpperCase(),
    testRecipients: String(s['Test recipients']).split(',').map(e => e.trim()).filter(Boolean),
    deadline: String(s['Deadline']).trim(),
    maxPerRun: Number(s['Max emails per run']) || 50,
    subject: String(s['Subject']),
    body: String(s['Body']),
    bodyHtml: String(s['Body HTML']),
  };
}

function fill_(text, fields) {
  return text.replace(/\{(\w+)\}/g, (m, key) => (key in fields ? fields[key] : m));
}

// Plain text joins the hard-wrapped lines of a prose paragraph (every line but
// the last over 60 characters) into one line; other paragraphs (link lines,
// signature) keep their breaks.
function render_(settings, row) {
  const fields = { first_name: row.first_name, deadline: settings.deadline, edit_url: row.edit_url, remove_url: row.remove_url };
  const esc = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  const paragraphs = settings.body.trim().split(/\n\s*\n/);
  const isProse = par => !par.includes('_url}') && par.split('\n').slice(0, -1).every(line => line.length > 60);
  const text = paragraphs.map(par => fill_(par.split('\n').join(isProse(par) ? ' ' : '\n'), fields)).join('\n\n');
  const escaped = Object.fromEntries(Object.entries(fields).map(([k, v]) => [k, esc(v)]));
  return { subject: fill_(settings.subject, fields), text, html: fill_(settings.bodyHtml, escaped) };
}

function send_(to, rendered, prefix) {
  MailApp.sendEmail(to, (prefix || '') + rendered.subject, rendered.text, {
    htmlBody: rendered.html,
    name: CONFIG.senderName,
  });
}

function runNoticeMailer(e) {
  const byTrigger = Boolean(e && e.triggerUid);
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) return;
  try {
    const ss = SpreadsheetApp.openById(CONFIG.workbookId);
    const settings = readSettings_(ss);
    const sheet = ss.getSheetByName('Recipients');
    const values = sheet.getDataRange().getValues();
    const head = values[0].map(String);
    const col = Object.fromEntries(head.map((h, i) => [h, i]));
    const rows = values.slice(1).map((r, i) => ({
      index: i + 2, name: String(r[col.name]), first_name: String(r[col.first_name]), email: String(r[col.email]).trim(),
      edit_url: String(r[col.edit_url]), remove_url: String(r[col.remove_url]), sentAt: r[col['Sent at']],
    }));
    let summary;

    if (settings.mode === 'TEST' && byTrigger) {
      return;
    } else if (settings.mode === 'TEST') {
      const own = rows.find(r => r.email.toLowerCase() === (settings.testRecipients[0] || '').toLowerCase()) || rows[0];
      send_(settings.testRecipients.join(','), render_(settings, own), '[TEST SAMPLE] ');
      summary = `sample for ${own.email} sent to ${settings.testRecipients.join(', ')}`;
    } else if (settings.mode === 'LIVE') {
      let left = Math.min(settings.maxPerRun, MailApp.getRemainingDailyQuota() - 5);
      let sent = 0, errors = 0;
      for (const row of rows) {
        if (row.sentAt || !row.email || left <= 0) continue;
        try {
          send_(row.email, render_(settings, row));
          sheet.getRange(row.index, col['Sent at'] + 1).setValue(new Date());
          sheet.getRange(row.index, col['Last error'] + 1).setValue('');
          sent += 1;
          left -= 1;
        } catch (e) {
          sheet.getRange(row.index, col['Last error'] + 1).setValue(String(e));
          errors += 1;
        }
      }
      const pending = rows.filter(r => !r.sentAt && r.email).length - sent;
      summary = `sent ${sent}; errors ${errors}; still to send ${pending}`;
    } else {
      summary = 'mode is neither TEST nor LIVE; nothing sent';
    }
    ss.getSheetByName('Run log').appendRow([new Date(), settings.mode, summary]);
    console.log(summary);
  } finally {
    lock.releaseLock();
  }
}
