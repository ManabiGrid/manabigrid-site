/**
 * ManabiGrid anonymous lesson ratings. Paste into the owner's Apps Script project.
 * No deployment is performed by this repository. See README.md before use.
 */
var RATING_CONFIG = Object.freeze({
  spreadsheetId: 'PASTE_SPREADSHEET_ID_HERE',
  sheetName: 'ratings',
  maxBodyLength: 512,
  windowMs: 60000,
  writePerMinute: 120,
  readPerMinute: 120,
  countCacheSeconds: 1200,
  unitCacheSeconds: 600,
  maxUnits: 200,
  lessonPerMinute: 20,
  maxRows: 100000,
  warnRows: 80000,
  lockTimeoutMs: 2000,
  cachePrefix: 'manabigrid-rating-v2:'
});

var RATING_HEADERS = Object.freeze(['timestamp', 'unit', 'lesson', 'rating', 'reason']);
var RATING_REASONS = Object.freeze(['examples', 'wording', 'jump', 'error']);

/** Owner-only setup: run manually once, before deploying the Web App. */
function prepareRatingSheet() {
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(RATING_CONFIG.lockTimeoutMs)) {
    throw new Error('rating_setup_busy');
  }
  try {
    var spreadsheet = ratingSpreadsheet_();
    var sheet = spreadsheet.getSheetByName(RATING_CONFIG.sheetName);
    if (!sheet) sheet = spreadsheet.insertSheet(RATING_CONFIG.sheetName);
    if (sheet.getLastRow() === 0) {
      sheet.getRange(1, 1, 1, RATING_HEADERS.length).setValues([RATING_HEADERS.slice()]);
    }
    ratingCheckHeaders_(sheet);
    sheet.setFrozenRows(1);
  } finally {
    lock.releaseLock();
  }
}

/** Accept URLSearchParams form bodies only; query parameters are forbidden. */
function doPost(e) {
  var fields;
  try {
    if (!e || (e.queryString !== undefined && e.queryString !== null && e.queryString !== '') ||
        !e.postData || typeof e.postData.type !== 'string' ||
        !/^application\/x-www-form-urlencoded(?:\s*;\s*charset=utf-8)?$/i.test(e.postData.type)) {
      return ratingJson_({ok: false, error: 'invalid_request'});
    }
    fields = ratingParseForm_(e.postData.contents, ['unit', 'lesson', 'rating', 'reason']);
    if (!fields || !ratingValidUnit_(fields.unit) || !ratingValidLesson_(fields.lesson) ||
        ['got', 'hard', 'lost'].indexOf(fields.rating) === -1 ||
        (Object.prototype.hasOwnProperty.call(fields, 'reason') &&
          (fields.rating === 'got' || RATING_REASONS.indexOf(fields.reason) === -1))) {
      return ratingJson_({ok: false, error: 'invalid_request'});
    }
  } catch (_) {
    return ratingJson_({ok: false, error: 'invalid_request'});
  }

  return ratingWithLock_(function () {
    var admissionError = ratingAdmissionError_('write', fields.unit, fields.lesson);
    if (admissionError) return {ok: false, error: admissionError};
    var sheet = ratingSheet_();
    var nextRow = sheet.getLastRow() + 1;
    // A hard ceiling that does not depend on CacheService keeps refreshes bounded.
    if (nextRow > RATING_CONFIG.maxRows) return {ok: false, error: 'rate_limited'};
    // getRange fails past the grid, and a new sheet starts with only about 1,000 rows.
    if (nextRow > sheet.getMaxRows()) sheet.insertRowsAfter(sheet.getMaxRows(), 1000);
    // Preserve numeric-looking unit IDs exactly; only these five cells are stored.
    sheet.getRange(nextRow, 2, 1, 4).setNumberFormat('@');
    sheet.getRange(nextRow, 1, 1, 5).setValues([
      [new Date(), fields.unit, fields.lesson, fields.rating, fields.reason || '']
    ]);
    SpreadsheetApp.flush();
    return {ok: true};
  });
}

/** Return the unit total only when more than ten got responses exist. */
function doGet(e) {
  var fields;
  try {
    fields = ratingParseForm_(e && e.queryString, ['unit']);
    if (!fields || !ratingValidUnit_(fields.unit)) {
      return ratingJson_({ok: false, error: 'invalid_request'});
    }
  } catch (_) {
    return ratingJson_({ok: false, error: 'invalid_request'});
  }

  // Execute-as-owner deployment: the user lock serializes read admission only.
  // GET never takes the script (write) lock and never opens the spreadsheet.
  return ratingWithLock_(function () {
    var admissionError = ratingAdmissionError_('read', fields.unit, null);
    if (admissionError) return {ok: false, error: admissionError};
    var key = RATING_CONFIG.cachePrefix + 'count:' + fields.unit;
    var raw = CacheService.getScriptCache().getAll([key])[key];
    if (!raw) return {ok: false, error: 'service_unavailable'};
    var value = JSON.parse(raw);
    if (value.unit !== fields.unit ||
        !(value.got === null || (Number.isSafeInteger(value.got) && value.got > 10))) {
      throw new Error('rating_cache_invalid');
    }
    return {unit: value.unit, got: value.got};
  }, 'read');
}

/** Owner-only: run once, then install a five-minute time-driven trigger.
 * A cache miss does not make public GET scan the sheet. Reads can be stale by
 * one refresh interval; an expired/evicted cache hides the count until refresh.
 */
function refreshRatingCounts() {
  var units = ratingAllowedUnits_();
  var totals = Object.create(null);
  units.forEach(function (unit) { totals[unit] = 0; });
  var sheet = ratingSheet_();
  var lastRow = sheet.getLastRow();
  if (lastRow > 1) {
    sheet.getRange(2, 2, lastRow - 1, 4).getValues().forEach(function (row) {
      if (Object.prototype.hasOwnProperty.call(totals, row[0]) &&
          ratingValidLesson_(row[1]) && row[2] === 'got' && row[3] === '') {
        totals[row[0]] += 1;
      }
    });
  }
  var updates = {};
  units.forEach(function (unit) {
    updates[RATING_CONFIG.cachePrefix + 'count:' + unit] = JSON.stringify({
      unit: unit, got: totals[unit] > 10 ? totals[unit] : null
    });
  });
  CacheService.getScriptCache().putAll(updates, RATING_CONFIG.countCacheSeconds);
  // Counts are already published; failing here makes Google notify the owner in time.
  if (lastRow >= RATING_CONFIG.warnRows) throw new Error('rating_sheet_nearly_full');
}

/** Deployment-owned allowlist, exported from the fresh site's units inventory. */
function ratingAllowedUnits_() {
  var cache = CacheService.getScriptCache();
  var key = RATING_CONFIG.cachePrefix + 'allowed-units';
  var raw = cache.getAll([key])[key];
  if (raw) {
    try {
      return ratingParseUnits_(raw);
    } catch (_) {
      // A malformed cache entry must never broaden the deployment allowlist.
    }
  }
  var units = ratingParseUnits_(PropertiesService.getScriptProperties().getProperty('RATING_ALLOWED_UNITS'));
  var updates = {};
  updates[key] = JSON.stringify(units);
  cache.putAll(updates, RATING_CONFIG.unitCacheSeconds);
  return units;
}

function ratingParseUnits_(raw) {
  var units;
  try {
    units = JSON.parse(raw);
  } catch (_) {
    throw new Error('rating_units_invalid');
  }
  if (!Array.isArray(units) || units.length === 0 || units.length > RATING_CONFIG.maxUnits ||
      units.some(function (unit, index) {
        var match = typeof unit === 'string' ? /^[a-z0-9-]{3,80}$/.exec(unit) : null;
        return match === null || match[0] !== unit || units.indexOf(unit) !== index;
      })) throw new Error('rating_units_invalid');
  return units;
}

/** Parse the URLSearchParams wire format without trusting flattened e.parameter. */
function ratingParseForm_(raw, allowedKeys) {
  if (typeof raw !== 'string' || raw.length === 0 || raw.length > RATING_CONFIG.maxBodyLength ||
      !/^[\x20-\x7e]+$/.test(raw)) return null;
  var fields = Object.create(null);
  var parts = raw.split('&');
  for (var i = 0; i < parts.length; i += 1) {
    var separator = parts[i].indexOf('=');
    if (separator <= 0) return null;
    var key = decodeURIComponent(parts[i].slice(0, separator).replace(/\+/g, ' '));
    var value = decodeURIComponent(parts[i].slice(separator + 1).replace(/\+/g, ' '));
    if (allowedKeys.indexOf(key) === -1 || Object.prototype.hasOwnProperty.call(fields, key)) return null;
    fields[key] = value;
  }
  return fields;
}

function ratingValidUnit_(unit) {
  if (typeof unit !== 'string') return false;
  var match = /^[a-z0-9-]{3,80}$/.exec(unit);
  // JavaScript's $ can also match before a final newline. Require the whole value.
  return match !== null && match[0] === unit;
}

function ratingValidLesson_(lesson) {
  return typeof lesson === 'string' && lesson.length === 3 && /^L\d{2}$/.test(lesson);
}

/** Check limits before loading units; reserve only for an allowlisted unit.
 * Caller holds the lane-specific lock. Unknown units consume no admission budget.
 */
function ratingAdmissionError_(lane, unit, lesson) {
  var cache = CacheService.getScriptCache();
  var now = Date.now();
  var keys = [RATING_CONFIG.cachePrefix + lane + ':global'];
  var limits = [lane === 'read' ? RATING_CONFIG.readPerMinute : RATING_CONFIG.writePerMinute];
  if (unit !== null && lesson !== null) {
    keys.push(RATING_CONFIG.cachePrefix + 'write:lesson:' + unit + ':' + lesson);
    limits.push(RATING_CONFIG.lessonPerMinute);
  }
  var cached = cache.getAll(keys);
  var updates = {};
  for (var i = 0; i < keys.length; i += 1) {
    var timestamps = cached[keys[i]] ? JSON.parse(cached[keys[i]]) : [];
    if (!Array.isArray(timestamps) || timestamps.some(function (stamp) {
      return typeof stamp !== 'number' || !isFinite(stamp) || stamp > now;
    })) throw new Error('rating_cache_invalid');
    timestamps = timestamps.filter(function (stamp) { return stamp > now - RATING_CONFIG.windowMs; });
    if (timestamps.length >= limits[i]) return 'rate_limited';
    timestamps.push(now);
    updates[keys[i]] = JSON.stringify(timestamps);
  }
  try {
    if (ratingAllowedUnits_().indexOf(unit) === -1) return 'invalid_request';
  } catch (_) {
    return 'invalid_request';
  }
  cache.putAll(updates, Math.ceil(RATING_CONFIG.windowMs / 1000));
  return null;
}

function ratingSpreadsheet_() {
  if (!/^[a-zA-Z0-9_-]{20,}$/.test(RATING_CONFIG.spreadsheetId) ||
      RATING_CONFIG.spreadsheetId === 'PASTE_SPREADSHEET_ID_HERE') {
    throw new Error('rating_not_configured');
  }
  return SpreadsheetApp.openById(RATING_CONFIG.spreadsheetId);
}

function ratingSheet_() {
  var sheet = ratingSpreadsheet_().getSheetByName(RATING_CONFIG.sheetName);
  if (!sheet) throw new Error('rating_not_configured');
  ratingCheckHeaders_(sheet);
  return sheet;
}

function ratingCheckHeaders_(sheet) {
  if (sheet.getLastRow() < 1 || sheet.getLastColumn() !== RATING_HEADERS.length) {
    throw new Error('rating_sheet_invalid');
  }
  var headers = sheet.getRange(1, 1, 1, RATING_HEADERS.length).getValues()[0];
  if (headers.some(function (value, index) { return value !== RATING_HEADERS[index]; })) {
    throw new Error('rating_sheet_invalid');
  }
}

function ratingWithLock_(operation, lane) {
  var lock;
  var locked = false;
  try {
    lock = lane === 'read' ? LockService.getUserLock() : LockService.getScriptLock();
    locked = lock.tryLock(RATING_CONFIG.lockTimeoutMs);
    if (!locked) return ratingJson_({ok: false, error: 'busy'});
    return ratingJson_(operation());
  } catch (_) {
    // Do not expose spreadsheet IDs, data, or exception details to anonymous users.
    return ratingJson_({ok: false, error: 'service_unavailable'});
  } finally {
    if (locked) lock.releaseLock();
  }
}

function ratingJson_(value) {
  return ContentService.createTextOutput(JSON.stringify(value)).setMimeType(ContentService.MimeType.JSON);
}
