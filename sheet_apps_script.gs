/**
 * Growth Log receiver. Paste into the Google Sheet's Extensions → Apps Script,
 * then Deploy → New deployment → Web app (Execute as: Me, Who has access: Anyone).
 * The web app URL is the only key, so keep it private (it lives in .env and GitHub Secrets).
 *
 * Accepts POST {"tabs": [{name, header, key, text, rows}]} from sheet_log.py.
 * A row whose key columns match an existing row replaces it; otherwise it is appended.
 */
function doPost(e) {
  var lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    var payload = JSON.parse(e.postData.contents);
    var ss = SpreadsheetApp.getActiveSpreadsheet();
    var tz = ss.getSpreadsheetTimeZone();
    var summary = {};
    payload.tabs.forEach(function (tab) {
      summary[tab.name] = writeTab(ss, tz, tab);
    });
    return reply({ ok: true, tabs: summary });
  } catch (err) {
    return reply({ ok: false, error: String(err) });
  } finally {
    lock.releaseLock();
  }
}

function writeTab(ss, tz, tab) {
  var sheet = ss.getSheetByName(tab.name) || ss.insertSheet(tab.name);
  var width = tab.header.length;
  var last = sheet.getLastRow();
  var data = last > 0 ? sheet.getRange(1, 1, last, width).getValues() : [];
  data[0] = tab.header;  // header always matches the latest version

  var keyIdx = tab.key.map(function (k) { return tab.header.indexOf(k); });
  var keyOf = function (row) {
    return keyIdx.map(function (i) { return norm(row[i], tz); }).join('|');
  };
  var where = {};
  for (var i = 1; i < data.length; i++) where[keyOf(data[i])] = i;

  var added = 0, updated = 0;
  tab.rows.forEach(function (row) {
    var k = keyOf(row);
    if (where.hasOwnProperty(k)) { data[where[k]] = row; updated++; }
    else { where[k] = data.length; data.push(row); added++; }
  });

  // IDs are 18 digits; store them as text so Sheets doesn't round them
  (tab.text || []).forEach(function (name) {
    var col = tab.header.indexOf(name) + 1;
    if (col > 0) sheet.getRange(1, col, Math.max(data.length, 2), 1).setNumberFormat('@');
  });
  sheet.getRange(1, 1, data.length, width).setValues(data);
  sheet.getRange(1, 1, 1, width).setFontWeight('bold');
  sheet.setFrozenRows(1);
  return { added: added, updated: updated };
}

function norm(v, tz) {
  if (v instanceof Date) {
    return Utilities.formatDate(v, tz, 'yyyy-MM-dd HH:mm').replace(/ 00:00$/, '');
  }
  return String(v).trim();
}

function reply(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
