'use strict';
// This helper may upgrade disposable copies. It must never receive the live file.
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
// iCost 4.7.x (25101000101) and 4.8.x (26081900101) share fileFormat 23 and all
// 25 business tables; 4.8.x only adds the optional ICAssetSortModel.regularAccountingIDs.
const SCHEMAS = [25101000101, 26081900101];
const ISSUES_URL = 'https://github.com/Uiye4096/icost-cli/issues';
const ISSUE_FEEDBACK = 'Try `icost update` (or `brew upgrade Uiye4096/tap/icost-cli`) first to upgrade to the latest version. ' +
  'If you are already on the latest version, please report your iCost version and the output of `icost doctor --json` at ' + ISSUES_URL + '.';
const OPTIONAL_PROPERTIES = {
  ICAssetSortModel: {regularAccountingIDs: 'data'},
};
const CONTEXT_PROPERTIES = {
  claimStatusType: 'int', claimId: 'string', isCustomClaim: 'bool', realClaimPrice: 'string',
  refundPrice: 'string', refundRelatedPkey: 'string', refundStatusType: 'int',
  transferType: 'int', feePrice: 'string', feeRelatedPkey: 'string',
  discountPrice: 'string', discountRelatedPkey: 'string', rates: 'string',
  totalInstallmentCount: 'int', currentInstallmentIndex: 'int', installmentPKey: 'string',
  originalInstallmentPKey: 'string', isOriginInstallment: 'bool', isNotCountAsset: 'bool',
  assetUpdateType: 'int', combinationFlag: 'int', combinationRelatedPkey: 'string', extraPrice: 'string',
  autoAccountKey: 'string', isAutoRecord: 'bool', feeInAssetPkey: 'string', discountInAssetPkey: 'string',
};
const REQUIRED_PROPERTIES = {
  ICAssetModel: {pKey: 'string', accountName: 'string', currency: 'string', status: 'int',
    isArchieve: 'bool', isHidden: 'bool', noUsedToRecord: 'bool', accountType: 'int', depositType: 'int', price: 'string', preferBookKey: 'string',
    classifyName: 'string', iconColorHex: 'string', groupId: 'string',
    isNoCount: 'bool', isHiddenCount: 'bool', borrowStartTp: 'double', borrowEndTp: 'double', remark: 'string',
    modifyTp: 'double', syncStatus: 'int', timestamp: 'double'},
  ICMutipleBookModel: {pKey: 'string', title: 'string', status: 'int', isArchived: 'bool', currency: 'string'},
  ICRecordTypeModelV2: {pKey: 'string', title: 'string', bookId: 'string', type: 'int', level: 'int',
    status: 'int', isDeleted: 'bool', isArchived: 'bool', releatedTypePkey: 'string', imageName: 'string',
    index: 'int', iconColorHex: 'string', iconStyle: 'int', isDefault: 'int', customIconUrl: 'string',
    timestamp: 'double', modifyTp: 'double', syncStatus: 'int'},
  ICRecordModel: {pKey: 'string', mutipleBookPkey: 'string', typePkey: 'string', price: 'string',
    currency: 'string', type: 'int', status: 'int', remark: 'string', accountID: 'string',
    fromAccountID: 'string', toAccountID: 'string', isNotCountOutcome: 'bool', isNoCountBudget: 'bool',
    tagKeys: 'string', locationName: 'string', locationShortName: 'string', locationInfo: 'string',
    timestamp: 'double', modifyTp: 'double', ...CONTEXT_PROPERTIES},
  ICRecordTagModel: {pKey: 'string', modifyTp: 'double', syncStatus: 'int', status: 'int', timestamp: 'double',
    title: 'string', index: 'int', groupId: 'string', colorhex: 'string', isArchived: 'bool'},
  ICRecordTagGroupModel: {pKey: 'string', modifyTp: 'double', syncStatus: 'int', status: 'int', timestamp: 'double',
    title: 'string', index: 'int', isArchived: 'bool'},
  ICAssetSortModel: {pKey: 'string', modifyTp: 'double', syncStatus: 'int', status: 'int', timestamp: 'double',
    accountIDs: 'data', bookAccountIDsJson: 'string', modelType: 'int'},
  ICAssetGroupModel: {pKey: 'string', modifyTp: 'double', syncStatus: 'int', status: 'int', timestamp: 'double',
    title: 'string', bookId: 'string', isCommon: 'bool'},
  ICSavingRecordModel: {pKey: 'string', modifyTp: 'double', syncStatus: 'int', status: 'int', timestamp: 'double',
    planName: 'string', iconName: 'string', iconColorHex: 'string', iconStyle: 'int',
    planType: 'int', startTp: 'double', endTp: 'double', cycleType: 'int',
    depositPrice: 'string', currency: 'string', continuousTime: 'string', targetPrice: 'string',
    savedPrice: 'string', enableTransfer: 'bool', startPrice: 'string', deltaPrice: 'string',
    relatedJson: 'string', clickjs: 'string', isArchived: 'bool'},
};

function fail(code, message) {
  const error = new Error(message);
  error.code = code;
  throw error;
}
function validatePath(file) {
  if (!file || fs.lstatSync(file).isSymbolicLink()) fail('UNSAFE_SNAPSHOT', 'Snapshot must be a regular file');
  const parent = path.dirname(file);
  if (fs.lstatSync(parent).isSymbolicLink()) fail('UNSAFE_SNAPSHOT', 'Snapshot parent cannot be a link');
  const realParent = fs.realpathSync(parent);
  const stat = fs.statSync(realParent);
  const fileStat = fs.statSync(file);
  if (fileStat.nlink !== 1 || fileStat.uid !== process.getuid() || (fileStat.mode & 0o077) !== 0 || path.dirname(realParent) !== fs.realpathSync(os.tmpdir()) ||
      !path.basename(realParent).startsWith('icost-cli-') ||
      path.basename(file) !== 'snapshot.realm' || !fs.statSync(file).isFile() ||
      (stat.mode & 0o777) !== 0o700 || stat.uid !== process.getuid()) {
    fail('UNSAFE_SNAPSHOT', 'Only a private, immediate temporary snapshot is allowed');
  }
  return fs.realpathSync(file);
}
function validateRequest(request) {
  if (!request || !['doctor', 'books', 'budgets', 'accounts', 'assetGroups', 'categories', 'records', 'tags', 'context',
    'catalog', 'finance', 'fullAudit', 'recordLookup', 'accountLookup', 'accountAnchors', 'currencyRates', 'writeContext',
    'savings', 'debts', 'regularPlans', 'templates', 'images', 'systemTables'].includes(request.action)) {
    fail('INVALID_QUERY', 'Unsupported reader action');
  }
  if (request.action === 'finance' &&
      (!Number.isFinite(request.fromEpochMs) || !Number.isFinite(request.toEpochMs) ||
       request.toEpochMs <= request.fromEpochMs || request.toEpochMs - request.fromEpochMs > 367 * 86400000)) {
    fail('INVALID_QUERY', 'Finance export requires a bounded date range of at most 367 days');
  }
  if (request.action === 'categories') {
    const hasBookId = request.bookId !== undefined;
    const hasBook = request.book !== undefined;
    if (hasBookId && hasBook) {
      fail('INVALID_QUERY', 'Use either bookId or book, not both');
    }
    const sel = hasBook ? request.book : request.bookId;
    if (typeof sel !== 'string' || !sel || sel.length > 512) {
      fail('INVALID_QUERY', 'A stable book ID is required');
    }
  }
  if (request.allBooks !== undefined && typeof request.allBooks !== 'boolean') {
    fail('INVALID_QUERY', 'allBooks must be boolean');
  }
  if (request.action === 'records') {
    if (request.allBooks === true) {
      if (request.bookId !== undefined || request.book !== undefined) {
        fail('INVALID_QUERY', 'Use either bookId or allBooks, not both');
      }
    } else {
      const hasBookId = request.bookId !== undefined;
      const hasBook = request.book !== undefined;
      if (hasBookId && hasBook) {
        fail('INVALID_QUERY', 'Use either bookId or book, not both');
      }
      const sel = hasBook ? request.book : request.bookId;
      if (typeof sel !== 'string' || !sel || sel.length > 512) {
        fail('INVALID_QUERY', 'A stable book ID is required');
      }
    }
  }
  if (request.includeInactive !== undefined && typeof request.includeInactive !== 'boolean') {
    fail('INVALID_QUERY', 'includeInactive must be boolean');
  }
  if (request.includeArchived !== undefined && typeof request.includeArchived !== 'boolean') {
    fail('INVALID_QUERY', 'includeArchived must be boolean');
  }
  if (request.includeBudgets !== undefined && typeof request.includeBudgets !== 'boolean') {
    fail('INVALID_QUERY', 'includeBudgets must be boolean');
  }
  if (request.includeRecordPkeys !== undefined && typeof request.includeRecordPkeys !== 'boolean') {
    fail('INVALID_QUERY', 'includeRecordPkeys must be boolean');
  }
  if (request.includeRegularPlans !== undefined && typeof request.includeRegularPlans !== 'boolean') {
    fail('INVALID_QUERY', 'includeRegularPlans must be boolean');
  }
  if (request.includeInstallmentRecords !== undefined && typeof request.includeInstallmentRecords !== 'boolean') {
    fail('INVALID_QUERY', 'includeInstallmentRecords must be boolean');
  }
  if (request.includeTemplates !== undefined && typeof request.includeTemplates !== 'boolean') {
    fail('INVALID_QUERY', 'includeTemplates must be boolean');
  }
  if (request.currency !== undefined && (typeof request.currency !== 'string' || !/^[A-Z]{3}$/.test(request.currency))) {
    fail('INVALID_QUERY', 'currency must be an uppercase three-letter code');
  }
  if (request.action === 'records') {
    if (!Number.isInteger(request.limit) || request.limit < 1 || request.limit > 500 ||
        !Number.isInteger(request.offset) || request.offset < 0 || request.offset > 1000000) {
      fail('INVALID_QUERY', 'Invalid page bounds');
    }
    for (const key of ['fromEpochMs', 'toEpochMs']) {
      if (request[key] !== null && request[key] !== undefined &&
          (typeof request[key] !== 'number' || !Number.isFinite(request[key]))) {
        fail('INVALID_QUERY', 'Invalid date boundary');
      }
    }
    if (request.fromEpochMs != null && request.toEpochMs != null && request.fromEpochMs >= request.toEpochMs) {
      fail('INVALID_QUERY', 'Expected a half-open increasing date range');
    }
  }
  if (request.action === 'context' && (typeof (request.book || request.bookId) !== 'string' ||
      !(request.book || request.bookId) || (request.book || request.bookId).length > 512)) {
    fail('INVALID_QUERY', 'A book name or ID is required');
  }
  if (request.action === 'context' &&
      (typeof request.marker !== 'string' || !/^icost-cli:[A-Za-z0-9_-]{1,64}$/.test(request.marker))) {
    fail('INVALID_QUERY', 'A bounded CLI marker is required');
  }
  if (request.action === 'recordLookup' &&
      (typeof request.recordId !== 'string' || !request.recordId || request.recordId.length > 512)) {
    fail('INVALID_QUERY', 'recordId must be a non-empty string up to 512 characters');
  }
  if (['accountLookup', 'accountAnchors'].includes(request.action) &&
      (typeof request.accountId !== 'string' || !request.accountId || request.accountId.length > 512)) {
    fail('INVALID_QUERY', 'accountId must be a non-empty string up to 512 characters');
  }
  if (request.action === 'accountAnchors' && request.limit !== undefined &&
      (!Number.isInteger(request.limit) || request.limit < 1 || request.limit > 20)) {
    fail('INVALID_QUERY', 'accountAnchors limit must be an integer 1..20');
  }
  if (request.action === 'writeContext') {
    for (const key of ['recordId', 'accountId', 'tagId', 'tagGroupId', 'categoryId', 'savingId', 'claimId',
                       'budgetId', 'bookId', 'refundKey', 'refundFallbackKey', 'feeKey', 'batchId',
                       'combinationId', 'regularId', 'installmentId', 'templateId',
                       'accountSelector', 'tagSelector', 'savingSelector']) {
      if (request[key] !== undefined && (typeof request[key] !== 'string' || !request[key] || request[key].length > 512)) {
        fail('INVALID_QUERY', `${key} must be a non-empty string up to 512 characters`);
      }
    }
    if (request.accountKind !== undefined && request.accountKind !== 'borrow' && request.accountKind !== 'lend') {
      fail('INVALID_QUERY', 'accountKind must be borrow or lend');
    }
    if (request.batchRequestIds !== undefined) {
      if (!Array.isArray(request.batchRequestIds) || request.batchRequestIds.length > 500 ||
          request.batchRequestIds.some(id => typeof id !== 'string' || !id || id.length > 128)) {
        fail('INVALID_QUERY', 'batchRequestIds must be an array of up to 500 non-empty request IDs');
      }
    }
    if (request.recordIds !== undefined) {
      if (!Array.isArray(request.recordIds) || request.recordIds.length > 5000 ||
          request.recordIds.some(id => typeof id !== 'string' || !id || id.length > 512)) {
        fail('INVALID_QUERY', 'recordIds must be an array of up to 5000 non-empty record IDs');
      }
    }
    if (request.nowEpochMs !== undefined && (typeof request.nowEpochMs !== 'number' || !Number.isFinite(request.nowEpochMs))) {
      fail('INVALID_QUERY', 'nowEpochMs must be a finite number');
    }
  }
}
function validateSchema(realm) {
  if (!SCHEMAS.includes(realm.schemaVersion)) fail('SCHEMA_UNSUPPORTED', `Validated schemas are ${SCHEMAS.join(', ')}; found ${realm.schemaVersion}. ${ISSUE_FEEDBACK}`);
  for (const [name, properties] of Object.entries(REQUIRED_PROPERTIES)) {
    const model = realm.schema.find(item => item.name === name);
    for (const [field, type] of Object.entries(properties)) {
      if (!model || model.properties[field]?.type !== type) {
        fail('SCHEMA_UNSUPPORTED', `Expected ${name}.${field} to have type ${type}`);
      }
    }
  }
  for (const [name, properties] of Object.entries(OPTIONAL_PROPERTIES)) {
    const model = realm.schema.find(item => item.name === name);
    for (const [field, type] of Object.entries(properties)) {
      const property = model && model.properties[field];
      if (property !== undefined && property.type !== type) {
        fail('SCHEMA_UNSUPPORTED', `Expected optional ${name}.${field} to have type ${type} when present`);
      }
    }
  }
}
function record(row) {
  return {
    id: row.pKey, bookId: row.mutipleBookPkey, categoryId: row.typePkey,
    amount: row.price, currency: row.currency, type: row.type, status: row.status,
    remark: row.remark, accountId: row.accountID,
    fromAccountId: row.fromAccountID, toAccountId: row.toAccountID,
    noCount: row.isNotCountOutcome, noBudget: row.isNoCountBudget,
    tagKeys: row.tagKeys === undefined ? null : row.tagKeys,
    timestamp: row.timestamp, modifyTp: row.modifyTp,
    financialContext: Object.fromEntries(Object.keys(CONTEXT_PROPERTIES).map(key => [key, row[key]])),
  };
}
function tagIdsOf(raw) {
  return typeof raw === 'string' ? raw.split('#').filter(Boolean) : [];
}
function recordDetail(row) {
  return {...record(row), categoryIconTitle: row.typeIconTitle, categoryIconName: row.typeIconName,
    syncStatus: row.syncStatus, rates: row.rates,
    imageKeys: row.imageKeys === undefined ? null : row.imageKeys,
    hasImagesData: Boolean(row.images && row.images.byteLength),
    claimRemark: row.claimRemark === undefined ? null : row.claimRemark,
    locationName: row.locationName === undefined ? null : row.locationName,
    locationShortName: row.locationShortName === undefined ? null : row.locationShortName,
    locationInfo: row.locationInfo === undefined ? null : row.locationInfo,
    tagIds: tagIdsOf(row.tagKeys)};
}
function accountDetail(row) {
  return {id: row.pKey, title: row.accountName, currency: row.currency, status: row.status,
    archived: row.isArchieve, hidden: row.isHidden, noUsedToRecord: row.noUsedToRecord,
    isNoCount: Boolean(row.isNoCount), isHiddenCount: Boolean(row.isHiddenCount),
    accountType: row.accountType, depositType: row.depositType, rawPrice: row.price, preferBookKey: row.preferBookKey,
    classifyName: row.classifyName === undefined ? null : row.classifyName,
    iconColorHex: row.iconColorHex === undefined ? null : row.iconColorHex,
    groupId: row.groupId === undefined ? null : row.groupId,
    borrowStartTp: row.borrowStartTp === undefined ? 0 : row.borrowStartTp,
    borrowEndTp: row.borrowEndTp === undefined ? 0 : row.borrowEndTp,
    installmentPrice: row.installmentPrice === undefined ? null : row.installmentPrice,
    debtLimit: row.debtLimit === undefined ? null : row.debtLimit,
    remark: row.remark === undefined ? '' : row.remark,
    modifyTp: row.modifyTp, syncStatus: row.syncStatus, timestamp: row.timestamp};
}
function savingDetail(row) {
  return {
    id: row.pKey, planName: row.planName, iconName: row.iconName,
    iconColorHex: row.iconColorHex === undefined ? null : row.iconColorHex,
    iconStyle: row.iconStyle, planType: row.planType,
    startTp: row.startTp, endTp: row.endTp, cycleType: row.cycleType,
    depositPrice: row.depositPrice === undefined ? null : row.depositPrice,
    currency: row.currency === undefined ? null : row.currency,
    continuousTime: row.continuousTime === undefined ? null : row.continuousTime,
    targetPrice: row.targetPrice === undefined ? null : row.targetPrice,
    savedPrice: row.savedPrice === undefined ? null : row.savedPrice,
    enableTransfer: Boolean(row.enableTransfer),
    startPrice: row.startPrice === undefined ? null : row.startPrice,
    deltaPrice: row.deltaPrice === undefined ? null : row.deltaPrice,
    relatedJson: row.relatedJson === undefined ? null : row.relatedJson,
    clickjs: row.clickjs === undefined ? null : row.clickjs,
    archived: Boolean(row.isArchived), status: row.status,
    syncStatus: row.syncStatus, modifyTp: row.modifyTp, timestamp: row.timestamp,
  };
}
function binaryToBase64(value) {
  if (value === null || value === undefined) return null;
  if (typeof value === 'string') return value;
  return Buffer.from(value).toString('base64');
}
function tagRef(row) {
  return {id: row.pKey, title: row.title, groupId: row.groupId === undefined ? null : row.groupId,
    index: row.index, colorhex: row.colorhex === undefined ? null : row.colorhex,
    archived: row.isArchived, status: row.status, syncStatus: row.syncStatus,
    modifyTp: row.modifyTp, timestamp: row.timestamp};
}
function tagGroupRef(row) {
  return {id: row.pKey, title: row.title, index: row.index, archived: row.isArchived,
    status: row.status, syncStatus: row.syncStatus, modifyTp: row.modifyTp, timestamp: row.timestamp};
}
function assetGroupRef(row) {
  return {id: row.pKey, title: row.title, bookId: row.bookId === undefined ? null : row.bookId,
    isCommon: row.isCommon, status: row.status, syncStatus: row.syncStatus,
    modifyTp: row.modifyTp, timestamp: row.timestamp};
}
function sortRowRef(row) {
  return {id: row.pKey, pKey: row.pKey, modelType: row.modelType, status: row.status,
    modifyTp: row.modifyTp, timestamp: row.timestamp, syncStatus: row.syncStatus,
    accountIDs: binaryToBase64(row.accountIDs),
    bookAccountIDsJson: binaryToBase64(row.bookAccountIDsJson)};
}
const TAG_TOKEN_RE = /^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$/;
function collectTagStats(realm, allTags) {
  const tagIds = new Set(allTags.map(tag => tag.id));
  const usage = new Map();
  let taggedRecords = 0, multiTagRecords = 0, malformedTagKeysRecords = 0, leadingHashRecords = 0;
  let danglingRecordCount = 0, danglingOccurrences = 0;
  const danglingTokens = new Map();
  for (const row of realm.objects('ICRecordModel')) {
    if (row.status !== 0 && row.status !== 1) continue;
    const raw = row.tagKeys;
    if (typeof raw !== 'string' || raw === '') continue;
    taggedRecords++;
    if (raw.startsWith('#')) leadingHashRecords++;
    const tokens = raw.split('#');
    const nonEmpty = tokens.filter(Boolean);
    if (tokens.some(token => !TAG_TOKEN_RE.test(token))) malformedTagKeysRecords++;
    if (nonEmpty.length > 1) multiTagRecords++;
    const seen = new Set();
    let hasDangling = false;
    for (const token of nonEmpty) {
      if (!tagIds.has(token)) {
        danglingOccurrences++;
        danglingTokens.set(token, (danglingTokens.get(token) || 0) + 1);
        hasDangling = true;
        continue;
      }
      if (seen.has(token)) continue;
      seen.add(token);
      usage.set(token, (usage.get(token) || 0) + 1);
    }
    if (hasDangling) danglingRecordCount++;
  }
  const templateUsage = new Map();
  let templateTaggedRecords = 0;
  for (const row of realm.objects('PSRegularAccountingModel')) {
    const raw = row.tagKeys;
    if (typeof raw !== 'string' || raw === '') continue;
    templateTaggedRecords++;
    for (const token of new Set(raw.split('#').filter(Boolean))) {
      templateUsage.set(token, (templateUsage.get(token) || 0) + 1);
    }
  }
  return {usage, templateUsage, taggedRecords, multiTagRecords, malformedTagKeysRecords,
    leadingHashRecords, danglingRecordCount, danglingOccurrences,
    danglingKeys: Array.from(danglingTokens.keys()).sort(),
    danglingTokenCounts: danglingTokens, templateTaggedRecords};
}
function regularPlanDetail(row) {
  const opt = (key, fallback = null) => (row[key] === undefined ? fallback : row[key]);
  return {
    id: row.pKey,
    templateId: opt('templateId'),
    name: opt('name'),
    repeatType: opt('repeatType', 0),
    startTimestamp: opt('startTimestamp', 0),
    endTimestamp: opt('endTimestamp', 0),
    repeatDays: binaryToBase64(opt('repeatDays')),
    symbol: opt('symbol'),
    workingTp: opt('workingTp', 0),
    price: opt('price'),
    accountId: opt('accountID'),
    currency: opt('currency'),
    bookId: opt('mutipleBookPkey'),
    categoryId: opt('typePkey'),
    remark: opt('remark'),
    categoryIconTitle: opt('typeIconTitle'),
    toAccountId: opt('toAccountID'),
    categoryIconName: opt('typeIconName'),
    feePrice: opt('feePrice'),
    feeAccountId: opt('feeAccountID'),
    discountPrice: opt('discountPrice'),
    discountAccountId: opt('discountAccountID'),
    isClaim: Boolean(opt('isClaim', false)),
    isNoCount: Boolean(opt('isNoCount', false)),
    isNoBudge: Boolean(opt('isNoBudge', false)),
    isArchived: Boolean(opt('isArchived', false)),
    isPaused: Boolean(opt('isPaused', false)),
    type: opt('type', 0),
    recordType: opt('recordType', 0),
    interval: opt('interval', 1),
    maxCount: opt('maxCount', 0),
    handledCount: opt('handledCount', 0),
    isInstallment: Boolean(opt('isInstallment', false)),
    installmentType: opt('installmentType', 0),
    totalInterest: opt('totalInterest'),
    deductType: opt('deductType', 0),
    remainderType: opt('remainderType', 0),
    roundType: opt('roundType', 0),
    isInterestNotOccupy: Boolean(opt('isInterestNotOccupy', false)),
    installmentFractionDigits: opt('installmentFractionDigits', 2),
    quotaRecoveredAmount: opt('quotaRecoveredAmount'),
    incluedInDebtType: opt('incluedInDebtType', 0),
    interestIncluedInDebtType: opt('interestIncluedInDebtType', 0),
    installmentPrices: opt('installmentPrices'),
    interestPrices: opt('interestPrices'),
    installmentStartTp: opt('installmentStartTp', 0),
    installmentAccountId: opt('installmentAccountId'),
    originRecordId: opt('originRecordId'),
    originalInstallmentPKey: opt('originalInstallmentPkey'),
    tagKeys: opt('tagKeys'),
    ungeneratedCount: opt('ungeneratedCount', 0),
    interestFractionDigits: opt('interestFractionDigits', 0),
    status: opt('status', 0),
    syncStatus: opt('syncStatus', 0),
    modifyTp: opt('modifyTp', 0),
    timestamp: opt('timestamp', 0),
  };
}
function templateDetail(row) {
  const opt = (key, fallback = null) => (row[key] === undefined ? fallback : row[key]);
  return {
    id: row.pKey,
    type: opt('type', 0),
    sourceType: opt('sourceType', 0),
    templateName: opt('templateName'),
    price: opt('price'),
    categoryIconName: opt('typeIconName'),
    categoryIconTitle: opt('typeIconTitle'),
    categoryId: opt('typePkey'),
    remark: opt('remark'),
    currency: opt('currency'),
    feePrice: opt('feePrice'),
    discountPrice: opt('discountPrice'),
    bookId: opt('mutipleBookPkey'),
    accountId: opt('accountID'),
    fromAccountId: opt('fromAccountID'),
    toAccountId: opt('toAccountID'),
    recordArchivedString: opt('recordArchivedString'),
    canClaim: Boolean(opt('canClaim', false)),
    index: opt('index', 0),
    isHidden: Boolean(opt('isHidden', false)),
    status: opt('status', 0),
    syncStatus: opt('syncStatus', 0),
    modifyTp: opt('modifyTp', 0),
    timestamp: opt('timestamp', 0),
  };
}
function imageRecordRef(row) {
  const dataLen = row.imageData ? row.imageData.byteLength : 0;
  return {
    id: row.pKey,
    imageByteLength: dataLen,
    status: row.status,
    syncStatus: row.syncStatus,
    modifyTp: row.modifyTp,
    timestamp: row.timestamp,
  };
}
function budgetDetail(row) {
  return {
    id: row.pKey,
    budgetType: row.budgetType,
    year: row.year,
    month: row.month,
    yearForWeekOfYear: row.yearForWeekOfYear,
    weekOfYear: row.weekOfYear,
    budget: row.budget === undefined ? null : row.budget,
    isDefault: Boolean(row.isDefault),
    bookId: row.mutipleBookPkey === undefined ? null : row.mutipleBookPkey,
    categoryBudgets: row.categoryBudgets === undefined ? null : row.categoryBudgets,
    noCountCategory: row.noCountCategory === undefined ? null : row.noCountCategory,
    status: row.status,
    syncStatus: row.syncStatus,
    modifyTp: row.modifyTp,
    timestamp: row.timestamp,
  };
}
function bookDetail(row) {
  return {
    id: row.pKey, title: row.title, status: row.status, archived: row.isArchived, currency: row.currency,
    type: row.type === undefined ? 0 : row.type,
    iconName: row.iconName === undefined ? null : row.iconName,
    iconColorHex: row.iconColorHex === undefined ? null : row.iconColorHex,
    customIconUrl: row.customIconUrl === undefined ? null : row.customIconUrl,
    iconStyle: row.iconStyle === undefined ? 0 : row.iconStyle,
    isDefault: Boolean(row.isDefault),
    isBuiltinDefault: false,
    modifyTp: row.modifyTp === undefined ? 0 : row.modifyTp,
    syncStatus: row.syncStatus === undefined ? 1 : row.syncStatus,
    timestamp: row.timestamp === undefined ? 0 : row.timestamp,
  };
}
function builtinDefaultBook(realm, hasModel) {
  let styleRow = null;
  if (hasModel('ICMutipleBookDefaultStyleModel')) {
    const styles = Array.from(realm.objects('ICMutipleBookDefaultStyleModel'))
      .filter(r => (r.status === 0 || r.status === 1) && !r.isArchived);
    if (styles.length) {
      styles.sort((a, b) => ((b.modifyTp || b.timestamp || 0) - (a.modifyTp || a.timestamp || 0)));
      styleRow = styles[0];
    }
  }
  return {
    id: 'default',
    name: 'default',
    title: (styleRow && styleRow.title) ? styleRow.title : '默认账本',
    status: 0,
    archived: styleRow ? Boolean(styleRow.isArchived) : false,
    currency: styleRow && styleRow.currency !== undefined ? styleRow.currency : null,
    type: 0,
    iconName: styleRow && styleRow.iconName !== undefined ? styleRow.iconName : null,
    iconColorHex: styleRow && styleRow.iconColorHex !== undefined ? styleRow.iconColorHex : null,
    customIconUrl: styleRow && styleRow.customIconUrl !== undefined ? styleRow.customIconUrl : null,
    iconStyle: styleRow && styleRow.iconStyle !== undefined ? styleRow.iconStyle : 0,
    isDefault: true,
    isBuiltinDefault: true,
    styleId: styleRow ? styleRow.pKey : null,
    modifyTp: styleRow && styleRow.modifyTp !== undefined ? styleRow.modifyTp : 0,
    syncStatus: styleRow && styleRow.syncStatus !== undefined ? styleRow.syncStatus : 1,
    timestamp: styleRow && styleRow.timestamp !== undefined ? styleRow.timestamp : 0,
  };
}
function query(realm, request) {
  const schemaByName = new Map(realm.schema.map(m => [m.name, m]));
  const hasModel = name => schemaByName.has(name);
  const findByPKey = (cls, id, dupMsg) => {
    const model = schemaByName.get(cls);
    if (model && model.primaryKey === 'pKey') {
      return realm.objectForPrimaryKey(cls, id) || null;
    }
    const rows = realm.objects(cls).filtered('pKey == $0', id);
    if (rows.length > 1) fail('READER_FAILED', dupMsg || `Duplicate ${cls} primary key`);
    return rows.length ? rows[0] : null;
  };
  let _allBooks = null;
  let _allCategories = null;
  let _allAccounts = null;
  let _allTags = null;
  let _allTagGroups = null;
  const getAllBooks = () => {
    if (_allBooks === null) {
      const customBooks = Array.from(realm.objects('ICMutipleBookModel')).map(bookDetail);
      const defaultBook = builtinDefaultBook(realm, hasModel);
      _allBooks = [defaultBook, ...customBooks];
    }
    return _allBooks;
  };
  const getAllCategories = () => {
    if (_allCategories === null) {
      _allCategories = Array.from(realm.objects('ICRecordTypeModelV2')).map(row => ({
        id: row.pKey, title: row.title, bookId: row.bookId, type: row.type, level: row.level,
        parentId: row.releatedTypePkey, status: row.status, deleted: row.isDeleted, archived: row.isArchived,
        iconName: row.imageName, imageName: row.imageName, iconStyle: row.iconStyle,
        iconColorHex: row.iconColorHex === undefined ? null : row.iconColorHex,
        customIconUrl: row.customIconUrl === undefined ? null : row.customIconUrl,
        index: row.index, isDefault: row.isDefault, timestamp: row.timestamp, modifyTp: row.modifyTp,
        syncStatus: row.syncStatus,
      }));
    }
    return _allCategories;
  };
  const getAllAccounts = () => {
    if (_allAccounts === null) {
      _allAccounts = Array.from(realm.objects('ICAssetModel')).map(accountDetail);
    }
    return _allAccounts;
  };
  const getAllTags = () => {
    if (_allTags === null) {
      _allTags = Array.from(realm.objects('ICRecordTagModel')).map(tagRef);
    }
    return _allTags;
  };
  const getAllTagGroups = () => {
    if (_allTagGroups === null) {
      _allTagGroups = Array.from(realm.objects('ICRecordTagGroupModel')).map(tagGroupRef);
    }
    return _allTagGroups;
  };
  // Active state for books/categories is status 0 or 1; status 2 is soft-deleted.
  const isActiveStatus = row => row.status === 0 || row.status === 1;
  const activeBook = row => isActiveStatus(row) && !row.archived;
  const activeCategory = row => isActiveStatus(row) && !row.archived && !row.deleted;
  const resolveActiveBook = selector => {
    const candidates = getAllBooks().filter(activeBook);
    const trimmed = typeof selector === 'string' ? selector.trim() : '';
    const byId = candidates.filter(row => row.id === selector);
    if (byId.length === 1) return byId[0];
    if (byId.length > 1) fail('AMBIGUOUS', 'Multiple items match; pass the stable ID');
    const byTitle = candidates.filter(row => row.title === selector);
    if (byTitle.length === 1) return byTitle[0];
    if (byTitle.length > 1) fail('AMBIGUOUS', 'Multiple items match; pass the stable ID');
    if (trimmed.toLowerCase() === 'default' || trimmed === '默认账本') {
      const def = candidates.filter(row => row.isBuiltinDefault || row.id === 'default');
      if (def.length === 1) return def[0];
    }
    fail('NOT_FOUND', 'No matching item');
  };
  switch (request.action) {
    case 'tags': {
      const allTags = getAllTags();
      const allTagGroups = getAllTagGroups();
      const stats = collectTagStats(realm, allTags);
      const groupById = new Map(allTagGroups.map(group => [group.id, group]));
      const groupOrder = new Map(allTagGroups.map((g, idx) => [g.id, idx]));
      const tagOrder = new Map(allTags.map((t, idx) => [t.id, idx]));
      const membersByGroup = new Map();
      for (const tag of allTags) {
        if (!tag.groupId) continue;
        let list = membersByGroup.get(tag.groupId);
        if (!list) {
          list = [];
          membersByGroup.set(tag.groupId, list);
        }
        list.push(tag);
      }
      const groups = allTagGroups.map(group => {
        const members = membersByGroup.get(group.id) || [];
        return {...group, tagCount: members.length,
          activeTagCount: members.filter(tag => !tag.archived).length};
      });
      groups.sort((a, b) => (a.index - b.index) || (groupOrder.get(a.id) - groupOrder.get(b.id)));
      const tags = allTags.map(tag => ({
        ...tag,
        groupTitle: tag.groupId ? (groupById.get(tag.groupId) || {}).title || null : null,
        usageCount: stats.usage.get(tag.id) || 0,
        usageActiveCount: stats.usage.get(tag.id) || 0,
        templateUsageCount: stats.templateUsage.get(tag.id) || 0,
      }));
      tags.sort((a, b) => (a.index - b.index) || (tagOrder.get(a.id) - tagOrder.get(b.id)));
      return {
        groups, tags,
        dangling: {
          pKeyCount: stats.danglingKeys.length,
          distinctPKeys: stats.danglingKeys.length,
          recordCount: stats.danglingRecordCount,
          occurrences: stats.danglingOccurrences,
          pKeys: stats.danglingKeys,
          counts: Object.fromEntries(stats.danglingTokenCounts),
        },
        summary: {
          totalTags: allTags.length,
          activeTags: allTags.filter(tag => !tag.archived).length,
          archivedTags: allTags.filter(tag => tag.archived).length,
          ungroupedTags: allTags.filter(tag => !tag.groupId).length,
          activeUngroupedTags: allTags.filter(tag => !tag.groupId && !tag.archived).length,
          totalGroups: allTagGroups.length,
          activeGroups: allTagGroups.filter(group => !group.archived).length,
          archivedGroups: allTagGroups.filter(group => group.archived).length,
          taggedRecords: stats.taggedRecords,
          multiTagRecords: stats.multiTagRecords,
          malformedTagKeysRecords: stats.malformedTagKeysRecords,
          leadingHashRecords: stats.leadingHashRecords,
          danglingPKeys: stats.danglingKeys.length,
          danglingRecordCount: stats.danglingRecordCount,
          danglingOccurrences: stats.danglingOccurrences,
          templateTaggedRecords: stats.templateTaggedRecords,
        },
      };
    }
    case 'doctor':
      return {realmReadable: true, realmVersion: JSON.parse(fs.readFileSync(
        path.join(__dirname, '..', 'node_modules/realm/package.json'), 'utf8')).version,
        nodeVersion: process.version, modelsCount: realm.schema.length};
    case 'books': return {items: getAllBooks().filter(row => request.includeArchived ? isActiveStatus(row) : activeBook(row))};
    case 'budgets': {
      const items = hasModel('ICBudgetModel') ? Array.from(realm.objects('ICBudgetModel'), budgetDetail) : [];
      return {items, books: getAllBooks(), categories: getAllCategories()};
    }
    case 'accounts': return {items: getAllAccounts().filter(row =>
      (request.includeInactive || (row.status === 1 && !row.archived && !row.hidden)) &&
      (request.currency === undefined || row.currency === request.currency))};
    case 'categories': {
      const targetBookId = request.book !== undefined ? resolveActiveBook(request.book).id : request.bookId;
      const allCategories = getAllCategories();
      if (targetBookId === 'default') {
        return {items: allCategories.filter(row =>
          (row.bookId === null || row.bookId === '') && (row.status === 0 || row.status === 1) &&
          !row.archived && !row.deleted)};
      }
      return {items: allCategories.filter(row =>
        row.bookId === targetBookId && activeCategory(row))};
    }
    case 'assetGroups': return {items: Array.from(realm.objects('ICAssetGroupModel'), assetGroupRef)};
    case 'savings': {
      const savings = Array.from(realm.objects('ICSavingRecordModel'), savingDetail);
      const relatedIds = new Set();
      for (const s of savings) {
        if (typeof s.relatedJson === 'string' && s.relatedJson) {
          try {
            const parsed = JSON.parse(s.relatedJson);
            if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
              for (const v of Object.values(parsed)) {
                if (typeof v === 'string' && v) relatedIds.add(v);
              }
            }
          } catch (error) { /* malformed relatedJson preserved raw */ }
        }
      }
      const relatedRecords = {};
      for (const rid of relatedIds) {
        const hit = findByPKey('ICRecordModel', rid, 'Duplicate record primary key');
        if (hit) relatedRecords[rid] = recordDetail(hit);
      }
      return {items: savings, relatedRecords, accounts: getAllAccounts()};
    }
    case 'debts': {
      const allAccounts = getAllAccounts();
      const debtAccounts = allAccounts.filter(a => a.accountType === 2);
      const debtIds = new Set(debtAccounts.map(a => a.id));
      const records = [];
      for (const row of realm.objects('ICRecordModel')) {
        if (row.status !== 0 && row.status !== 1) continue;
        if (debtIds.has(row.accountID) || debtIds.has(row.fromAccountID) || debtIds.has(row.toAccountID)) {
          records.push(recordDetail(row));
        }
      }
      records.sort((a, b) => (b.timestamp - a.timestamp) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
      return {accounts: debtAccounts, allAccounts, records};
    }
    case 'catalog': return {books: getAllBooks(), categories: getAllCategories(), accounts: getAllAccounts()};
    case 'finance': {
      const rows = realm.objects('ICRecordModel').filtered(
        '(status == 0 OR status == 1) AND timestamp >= $0 AND timestamp < $1',
        request.fromEpochMs, request.toEpochMs).sorted([['timestamp', true], ['pKey', false]]);
      if (rows.length > 100000) fail('INVALID_QUERY', 'Finance export exceeds 100000 records; narrow the date range');
      return {books: getAllBooks(), categories: getAllCategories(), accounts: getAllAccounts(),
        records: Array.from(rows, recordDetail), total: rows.length};
    }
    case 'fullAudit': {
      const rows = realm.objects('ICRecordModel').filtered(
        'status == 0 OR status == 1').sorted([['timestamp', false], ['pKey', false]]);
      if (rows.length > 200000) fail('INVALID_QUERY', 'fullAudit exceeds 200000 active records');
      const regularPlans = Array.from(realm.objects('PSRegularAccountingModel'), regularPlanDetail);
      const templates = hasModel('ICTempleteModel') ? Array.from(realm.objects('ICTempleteModel'), templateDetail) : [];
      const models = Array.from(realm.objects('ICCurrencyModel'))
        .filter(r => r.identifier === 'CNY' && typeof r.defaultRates === 'string' && r.defaultRates);
      let currencyRates = null;
      if (models.length) {
        models.sort((a, b) => (a.timestamp || 0) - (b.timestamp || 0));
        const model = models[models.length - 1];
        try {
          const rates = JSON.parse(model.defaultRates);
          if (rates && typeof rates === 'object' && !Array.isArray(rates)) {
            currencyRates = {base: 'CNY', rates, sourceModelId: model.pKey, sourceTimestamp: model.timestamp};
          }
        } catch (error) { currencyRates = null; }
      }
      return {
        books: getAllBooks(), categories: getAllCategories(), accounts: getAllAccounts(),
        tags: getAllTags(), tagGroups: getAllTagGroups(), regularPlans, templates,
        budgets: hasModel('ICBudgetModel') ? Array.from(realm.objects('ICBudgetModel'), budgetDetail) : [],
        savings: Array.from(realm.objects('ICSavingRecordModel'), savingDetail),
        currencyRates,
        records: Array.from(rows, recordDetail), total: rows.length,
      };
    }
    case 'regularPlans': {
      const plans = Array.from(realm.objects('PSRegularAccountingModel'), regularPlanDetail);
      const instRecords = Array.from(realm.objects('ICRecordModel')
        .filtered('(status == 0 OR status == 1) AND (installmentPKey != nil AND installmentPKey != $0 OR (type == 3 AND (transferType == 4 OR transferType == 5 OR transferType == 6)))', ''),
        recordDetail);
      return {items: plans, installmentRecords: instRecords, books: getAllBooks(), categories: getAllCategories(),
        accounts: getAllAccounts(), tags: getAllTags()};
    }
    case 'templates': {
      const items = hasModel('ICTempleteModel') ? Array.from(realm.objects('ICTempleteModel'), templateDetail) : [];
      return {items, books: getAllBooks(), categories: getAllCategories(), accounts: getAllAccounts()};
    }
    case 'images': {
      const imageModels = hasModel('ICImageRecordModel') ? Array.from(realm.objects('ICImageRecordModel'), imageRecordRef) : [];
      const linkedRecords = [];
      for (const row of realm.objects('ICRecordModel').filtered('status == 0 OR status == 1')) {
        const hasKeys = typeof row.imageKeys === 'string' && row.imageKeys.trim() !== '';
        const hasData = Boolean(row.images && row.images.byteLength);
        if (hasKeys || hasData) linkedRecords.push(recordDetail(row));
      }
      return {imageModels, records: linkedRecords, books: getAllBooks(), categories: getAllCategories(), accounts: getAllAccounts()};
    }
    case 'systemTables': {
      const tableCounts = realm.schema.map(m => ({name: m.name, rows: realm.objects(m.name).length}));
      const pick = (name, mapper) => hasModel(name) ? Array.from(realm.objects(name), mapper) : [];
      return {
        tableCounts,
        users: pick('ICUserModel', r => ({id: r.pKey, userName: r.userName, url: r.url,
          hasAvatarData: Boolean(r.userImageData && r.userImageData.byteLength),
          status: r.status, syncStatus: r.syncStatus, modifyTp: r.modifyTp, timestamp: r.timestamp})),
        vipMemberships: pick('ICVipMembershipModel', r => ({id: r.pKey, isLifetimeVIP: Boolean(r.isLifetimeVIP),
          status: r.status, syncStatus: r.syncStatus, modifyTp: r.modifyTp, timestamp: r.timestamp})),
        defaultStyles: pick('ICMutipleBookDefaultStyleModel', r => ({id: r.pKey, title: r.title,
          iconName: r.iconName, iconColorHex: r.iconColorHex, customIconUrl: r.customIconUrl,
          iconStyle: r.iconStyle, isArchived: Boolean(r.isArchived), currency: r.currency,
          status: r.status, syncStatus: r.syncStatus, modifyTp: r.modifyTp, timestamp: r.timestamp})),
        userDefaults: pick('ICUserDefaultSyncModel', r => ({id: r.pKey, value: r.value,
          status: r.status, syncStatus: r.syncStatus, modifyTp: r.modifyTp, timestamp: r.timestamp})),
        icloudBackups: pick('ICICloudDataModel', r => ({id: r.pKey, device: r.device, isManual: Boolean(r.isManual),
          isRemote: Boolean(r.isRemote), recordCount: r.recordCount, assetCount: r.assetCount, bookCount: r.bookCount,
          localFileSize: r.localFileSize, localFilePath: r.localFilePath,
          status: r.status, syncStatus: r.syncStatus, modifyTp: r.modifyTp, timestamp: r.timestamp})),
        importHistory: pick('ICImportHistoryModel', r => ({id: r.pKey, sourceType: r.sourceType,
          recordCount: r.recordCount, fileName: r.fileName, isJustKey: Boolean(r.isJustKey),
          status: r.status, syncStatus: r.syncStatus, modifyTp: r.modifyTp, timestamp: r.timestamp})),
      };
    }
    case 'context': {
      const allBooks = getAllBooks();
      const allCategories = getAllCategories();
      const selector = request.book || request.bookId;
      const candidates = allBooks.filter(activeBook);
      const byId = candidates.filter(row => row.id === selector);
      let selected = byId.length ? byId : candidates.filter(row => row.title === selector);
      if (!selected.length && typeof selector === 'string' &&
          (selector.toLowerCase() === 'default' || selector === '默认账本')) {
        selected = candidates.filter(row => row.isBuiltinDefault || row.id === 'default');
      }
      const selectedBook = selected.length === 1 ? selected[0] : null;
      const categories = !selectedBook ? [] :
        (selectedBook.isBuiltinDefault || selectedBook.id === 'default')
          ? allCategories.filter(row => row.bookId === null || row.bookId === '')
          : allCategories.filter(row => row.bookId === selectedBook.id);
      const matches = realm.objects('ICRecordModel').filtered(
        '(status == 0 OR status == 1) AND (remark == $0 OR remark BEGINSWITH $1)', request.marker, request.marker + '\n');
      return {books: allBooks, categories,
        accounts: getAllAccounts(), tags: getAllTags(), records: matches.slice(0, 2).map(record), matchCount: matches.length};
    }
    case 'recordLookup': {
      const hit = findByPKey('ICRecordModel', request.recordId, 'Duplicate record primary key');
      return {item: hit ? recordDetail(hit) : null};
    }
    case 'accountLookup': {
      const hit = findByPKey('ICAssetModel', request.accountId, 'Duplicate account primary key');
      if (!hit) return {item: null, touchRecord: null};
      const related = realm.objects('ICRecordModel').filtered(
        '(status == 0 OR status == 1) AND (accountID == $0 OR fromAccountID == $0 OR toAccountID == $0)',
        request.accountId).sorted([['timestamp', true], ['pKey', false]]);
      let touchRecord = null;
      for (const r of related) {
        if (typeof r.price === 'string' && r.type !== 2) {
          touchRecord = {id: r.pKey, price: r.price, modifyTp: r.modifyTp, syncStatus: r.syncStatus, status: r.status};
          break;
        }
      }
      return {item: accountDetail(hit), touchRecord};
    }
    case 'accountAnchors': {
      const limit = request.limit === undefined ? 5 : request.limit;
      const rows = realm.objects('ICRecordModel').filtered('type == 2 AND accountID == $0', request.accountId)
        .sorted([['timestamp', true], ['pKey', false]]);
      return {items: Array.from(rows.slice(0, limit), recordDetail)};
    }
    case 'currencyRates': {
      if (typeof realm.objects('ICCurrencyModel').length !== 'number') fail('READER_FAILED', 'currency table missing');
      const models = Array.from(realm.objects('ICCurrencyModel')).filter(r => r.identifier === 'CNY' && typeof r.defaultRates === 'string' && r.defaultRates);
      if (!models.length) fail('READER_FAILED', 'CNY default rates are unavailable');
      models.sort((a, b) => (a.timestamp || 0) - (b.timestamp || 0));
      const model = models[models.length - 1];
      let rates;
      try { rates = JSON.parse(model.defaultRates); }
      catch (error) { fail('READER_FAILED', 'CNY defaultRates is not valid JSON'); }
      if (!rates || typeof rates !== 'object' || Array.isArray(rates)) fail('READER_FAILED', 'CNY defaultRates is not an object');
      return {base: 'CNY', rates, sourceModelId: model.pKey, sourceTimestamp: model.timestamp};
    }
    case 'writeContext': {
      const allBooks = getAllBooks();
      const allCategories = getAllCategories();
      const allAccounts = getAllAccounts();
      const allTags = getAllTags();
      const allTagGroups = getAllTagGroups();
      const allSavings = Array.from(realm.objects('ICSavingRecordModel'), savingDetail);
      let effectiveAccountId = request.accountId;
      if (effectiveAccountId === undefined && request.accountSelector !== undefined) {
        let pool = allAccounts;
        if (request.accountKind === 'borrow' || request.accountKind === 'lend') {
          const dep = request.accountKind === 'borrow' ? 0 : 1;
          pool = allAccounts.filter(a => a.accountType === 2 && a.depositType === dep && a.status !== 2);
        }
        const byId = pool.filter(a => a.id === request.accountSelector);
        const matches = byId.length ? byId : pool.filter(a => a.title === request.accountSelector);
        if (matches.length === 1) effectiveAccountId = matches[0].id;
      }
      let effectiveTagId = request.tagId;
      if (effectiveTagId === undefined && request.tagSelector !== undefined) {
        const byId = allTags.filter(t => t.id === request.tagSelector);
        const matches = byId.length ? byId : allTags.filter(t => t.title === request.tagSelector);
        if (matches.length === 1) effectiveTagId = matches[0].id;
      }
      let effectiveSavingId = request.savingId;
      if (effectiveSavingId === undefined && request.savingSelector !== undefined) {
        const activeSavings = allSavings.filter(s => s.status !== 2);
        const byId = activeSavings.filter(s => s.id === request.savingSelector);
        const matches = byId.length ? byId : activeSavings.filter(s => s.planName === request.savingSelector);
        if (matches.length === 1) effectiveSavingId = matches[0].id;
      }
      let tagItem = null;
      let tagGroupItem = null;
      let categoryItem = null;
      let tagRefs = [];
      let categoryRefs = [];
      let templateRefs = [];
      let budgetRefs = [];
      let recordMap = {};
      if (request.recordIds !== undefined) {
        for (const id of request.recordIds) {
          const hit = findByPKey('ICRecordModel', id, 'Duplicate record primary key');
          recordMap[id] = hit ? recordDetail(hit) : null;
        }
      }
      if (effectiveTagId !== undefined) {
        const hit = findByPKey('ICRecordTagModel', effectiveTagId, 'Duplicate tag primary key');
        tagItem = hit ? tagRef(hit) : null;
        tagRefs = Array.from(realm.objects('ICRecordModel'))
          .filter(row => (row.status === 0 || row.status === 1) && tagIdsOf(row.tagKeys).includes(effectiveTagId))
          .map(recordDetail);
      }
      if (request.tagGroupId !== undefined) {
        const hit = findByPKey('ICRecordTagGroupModel', request.tagGroupId, 'Duplicate tag group primary key');
        tagGroupItem = hit ? tagGroupRef(hit) : null;
      }
      if (request.categoryId !== undefined) {
        const hit = findByPKey('ICRecordTypeModelV2', request.categoryId, 'Duplicate category primary key');
        categoryItem = hit ? allCategories.find(c => c.id === request.categoryId) : null;
        categoryRefs = Array.from(realm.objects('ICRecordModel')
          .filtered('(status == 0 OR status == 1) AND typePkey == $0', request.categoryId)).map(recordDetail);
        templateRefs = Array.from(realm.objects('PSRegularAccountingModel'))
          .filter(row => row.typePkey === request.categoryId)
          .map(row => ({id: row.pKey, name: row.name, typePkey: row.typePkey,
            typeIconTitle: row.typeIconTitle, typeIconName: row.typeIconName, status: row.status}));
        for (const row of realm.objects('ICBudgetModel')) {
          let hitBudget = false;
          if (typeof row.categoryBudgets === 'string' && row.categoryBudgets) {
            try {
              const parsed = JSON.parse(row.categoryBudgets);
              if (parsed && typeof parsed === 'object' && !Array.isArray(parsed) &&
                  Object.prototype.hasOwnProperty.call(parsed, request.categoryId)) hitBudget = true;
            } catch (error) { /* unreadable budget JSON is reported below as raw */ }
          }
          if (typeof row.noCountCategory === 'string' && row.noCountCategory) {
            try {
              const parsed = JSON.parse(row.noCountCategory);
              if (Array.isArray(parsed) && parsed.includes(request.categoryId)) hitBudget = true;
            } catch (error) { /* ignore malformed noCountCategory */ }
          }
          if (hitBudget) budgetRefs.push({id: row.pKey, status: row.status, budgetType: row.budgetType,
            year: row.year, month: row.month});
        }
      }
      let recordItem = null;
      if (request.recordId !== undefined) {
        const hit = findByPKey('ICRecordModel', request.recordId, 'Duplicate record primary key');
        recordItem = hit ? recordDetail(hit) : null;
      }
      let claimGroup = [];
      const recordClaimId = (recordItem && recordItem.financialContext && recordItem.financialContext.claimId) ? recordItem.financialContext.claimId : null;
      const claimLookupId = recordClaimId || (request.claimId !== undefined ? request.claimId : null);
      if (claimLookupId) {
        claimGroup = Array.from(realm.objects('ICRecordModel')
          .filtered('claimId == $0', claimLookupId)
          .sorted([['claimStatusType', false], ['timestamp', false], ['pKey', false]]), recordDetail);
      }
      let refundGroup = [];
      const recRefundKey = (recordItem && recordItem.financialContext && recordItem.financialContext.refundRelatedPkey) ? recordItem.financialContext.refundRelatedPkey : null;
      const refundLookupRaw = request.refundKey !== undefined ? request.refundKey : (recRefundKey || request.refundFallbackKey || null);
      if (refundLookupRaw) {
        const wantedTokens = new Set(String(refundLookupRaw).split(',').map(s => s.trim()).filter(Boolean));
        if (wantedTokens.size) {
          for (const row of realm.objects('ICRecordModel')) {
            if (!row.refundRelatedPkey) continue;
            const rowTokens = String(row.refundRelatedPkey).split(',').map(s => s.trim()).filter(Boolean);
            if (rowTokens.some(t => wantedTokens.has(t))) {
              refundGroup.push(recordDetail(row));
            }
          }
          refundGroup.sort((a, b) => (a.timestamp - b.timestamp) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
        }
      }
      let feePair = [];
      const feeLookupId = request.feeKey !== undefined ? request.feeKey : (recordItem ? recordItem.id : null);
      if (feeLookupId) {
        const seenFeeIds = new Set();
        const addFeeRow = row => {
          if (row && !seenFeeIds.has(row.pKey)) {
            seenFeeIds.add(row.pKey);
            feePair.push(recordDetail(row));
          }
        };
        const center = findByPKey('ICRecordModel', feeLookupId, 'Duplicate record primary key');
        if (center) {
          addFeeRow(center);
          if (center.feeRelatedPkey) {
            const partner = findByPKey('ICRecordModel', center.feeRelatedPkey, 'Duplicate record primary key');
            if (partner) addFeeRow(partner);
          }
        }
        for (const parentRow of realm.objects('ICRecordModel').filtered('feeRelatedPkey == $0', feeLookupId)) {
          addFeeRow(parentRow);
        }
      }
      let batchRecords = [];
      if (request.batchId !== undefined) {
        const bid = request.batchId;
        const importRe = new RegExp('^icost-cli:import_' + bid.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '_r[0-9]+(?:\\n|$)');
        const directRe = new RegExp('^icost-cli:' + bid.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '(?:\\n|$)');
        const reqSet = new Set(request.batchRequestIds || []);
        for (const row of realm.objects('ICRecordModel').filtered('status == 0 OR status == 1')) {
          const rm = row.remark;
          if (typeof rm !== 'string' || !rm.startsWith('icost-cli:')) continue;
          let matched = importRe.test(rm) || directRe.test(rm);
          if (!matched && reqSet.size) {
            const nl = rm.indexOf('\n');
            const token = (nl >= 0 ? rm.slice(10, nl) : rm.slice(10));
            if (reqSet.has(token)) matched = true;
          }
          if (matched) batchRecords.push(recordDetail(row));
        }
        batchRecords.sort((a, b) => (a.timestamp - b.timestamp) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
      }
      let budgetsList = [];
      let budgetItem = null;
      if ((request.includeBudgets || request.budgetId !== undefined) && hasModel('ICBudgetModel')) {
        budgetsList = Array.from(realm.objects('ICBudgetModel'), budgetDetail);
        if (request.budgetId !== undefined) {
          budgetItem = budgetsList.find(b => b.id === request.budgetId) || null;
        }
      }
      let bookItem = null;
      if (request.bookId !== undefined) {
        bookItem = allBooks.find(b => b.id === request.bookId) || null;
      }
      let accountItem = null;
      let touchRecord = null;
      let anchors = [];
      let accountRefs = [];
      let accountTemplateRefs = [];
      let futureRecordCount = null;
      let futureAnchorCount = null;
      if (effectiveAccountId !== undefined) {
        const hit = findByPKey('ICAssetModel', effectiveAccountId, 'Duplicate account primary key');
        if (hit) {
          accountItem = accountDetail(hit);
          const related = realm.objects('ICRecordModel').filtered(
            '(status == 0 OR status == 1) AND (accountID == $0 OR fromAccountID == $0 OR toAccountID == $0)',
            effectiveAccountId).sorted([['timestamp', true], ['pKey', false]]);
          for (const r of related) {
            if (typeof r.price === 'string' && r.type !== 2) {
              touchRecord = {id: r.pKey, price: r.price, modifyTp: r.modifyTp, syncStatus: r.syncStatus, status: r.status};
              break;
            }
          }
          accountRefs = Array.from(realm.objects('ICRecordModel').filtered(
            '(status == 0 OR status == 1) AND (accountID == $0 OR fromAccountID == $0 OR toAccountID == $0 OR feeInAssetPkey == $0 OR discountInAssetPkey == $0)',
            effectiveAccountId), recordDetail);
          accountTemplateRefs = Array.from(realm.objects('PSRegularAccountingModel'))
            .filter(row => row.status !== 2 && (row.accountID === effectiveAccountId ||
              row.toAccountID === effectiveAccountId || row.feeAccountID === effectiveAccountId ||
              row.discountAccountID === effectiveAccountId || row.installmentAccountId === effectiveAccountId))
            .map(row => ({id: row.pKey, name: row.name, status: row.status}));
          anchors = Array.from(realm.objects('ICRecordModel')
            .filtered('type == 2 AND accountID == $0', effectiveAccountId)
            .sorted([['timestamp', true], ['pKey', false]]).slice(0, 5), recordDetail);
          if (typeof request.nowEpochMs === 'number') {
            futureRecordCount = 0;
            futureAnchorCount = 0;
            const scoped = realm.objects('ICRecordModel').filtered(
              '(status == 0 OR status == 1) AND (accountID == $0 OR fromAccountID == $0 OR toAccountID == $0) AND timestamp > $1',
              effectiveAccountId, request.nowEpochMs);
            for (const r of scoped) {
              if (r.type === 2) futureAnchorCount++; else futureRecordCount++;
            }
          }
        }
      }
      let savingItem = null;
      let savingRefs = {};
      if (effectiveSavingId !== undefined) {
        const hit = findByPKey('ICSavingRecordModel', effectiveSavingId, 'Duplicate saving primary key');
        if (hit) {
          savingItem = savingDetail(hit);
          if (typeof savingItem.relatedJson === 'string' && savingItem.relatedJson) {
            try {
              const parsed = JSON.parse(savingItem.relatedJson);
              if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
                for (const rid of Object.values(parsed)) {
                  if (typeof rid === 'string' && rid) {
                    const rhit = findByPKey('ICRecordModel', rid, 'Duplicate record primary key');
                    if (rhit) savingRefs[rid] = recordDetail(rhit);
                  }
                }
              }
            } catch (error) { /* malformed relatedJson handled in planner */ }
          }
        }
      }
      const models = Array.from(realm.objects('ICCurrencyModel'))
        .filter(r => r.identifier === 'CNY' && typeof r.defaultRates === 'string' && r.defaultRates);
      let currencyRates = null;
      if (models.length) {
        models.sort((a, b) => (a.timestamp || 0) - (b.timestamp || 0));
        const model = models[models.length - 1];
        try {
          const rates = JSON.parse(model.defaultRates);
          if (rates && typeof rates === 'object' && !Array.isArray(rates)) {
            currencyRates = {base: 'CNY', rates, sourceModelId: model.pKey, sourceTimestamp: model.timestamp};
          }
        } catch (error) { currencyRates = null; }
      }
      const latestAnchorsByAccount = {};
      for (const arow of realm.objects('ICRecordModel').filtered('(status == 0 OR status == 1) AND type == 2')) {
        if (!arow.accountID) continue;
        const prev = latestAnchorsByAccount[arow.accountID];
        const ts = arow.timestamp || 0;
        if (!prev || ts > prev.timestamp || (ts === prev.timestamp && arow.pKey > prev.id)) {
          latestAnchorsByAccount[arow.accountID] = {id: arow.pKey, timestamp: ts, amount: arow.price};
        }
      }
      let existingRecordPkeys = null;
      let existingRefundKeys = null;
      if (request.includeRecordPkeys) {
        const pks = [];
        const rks = new Set();
        for (const r of realm.objects('ICRecordModel')) {
          if (r.pKey) pks.push(r.pKey);
          if (r.refundRelatedPkey) {
            for (const tok of String(r.refundRelatedPkey).split(',')) {
              const t = tok.trim();
              if (t) rks.add(t);
            }
          }
        }
        existingRecordPkeys = pks;
        existingRefundKeys = Array.from(rks);
      }
      let combinationGroup = [];
      if (request.combinationId !== undefined) {
        const seenCombo = new Set();
        const addCombo = row => {
          if (row && !seenCombo.has(row.pKey)) {
            seenCombo.add(row.pKey);
            combinationGroup.push(recordDetail(row));
          }
        };
        const center = findByPKey('ICRecordModel', request.combinationId, 'Duplicate record primary key');
        if (center) {
          addCombo(center);
          let mainRow = center;
          if (center.combinationFlag === 0 && center.combinationRelatedPkey) {
            const pRow = findByPKey('ICRecordModel', center.combinationRelatedPkey, 'Duplicate record primary key');
            if (pRow) {
              mainRow = pRow;
              addCombo(mainRow);
            }
          }
          if (mainRow && mainRow.combinationFlag === 1) {
            if (mainRow.combinationRelatedPkey) {
              for (const tok of String(mainRow.combinationRelatedPkey).split(',')) {
                const t = tok.trim();
                if (!t) continue;
                const cr = findByPKey('ICRecordModel', t, 'Duplicate record primary key');
                if (cr) addCombo(cr);
              }
            }
            for (const cr of realm.objects('ICRecordModel').filtered('combinationRelatedPkey == $0', mainRow.pKey)) {
              addCombo(cr);
            }
          }
        }
        combinationGroup.sort((a, b) => (b.financialContext.combinationFlag - a.financialContext.combinationFlag) ||
          (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
      }
      let regularPlans = [];
      let regularItem = null;
      if (request.includeRegularPlans || request.regularId !== undefined) {
        regularPlans = Array.from(realm.objects('PSRegularAccountingModel'), regularPlanDetail);
        if (request.regularId !== undefined) {
          regularItem = regularPlans.find(r => r.id === request.regularId) || null;
        }
      }
      let installmentRecords = [];
      if (request.includeInstallmentRecords || request.installmentId !== undefined) {
        const targetInstId = request.installmentId || null;
        const rows = targetInstId
          ? realm.objects('ICRecordModel').filtered(
              '(status == 0 OR status == 1) AND installmentPKey == $0', targetInstId)
          : realm.objects('ICRecordModel').filtered(
              '(status == 0 OR status == 1) AND (installmentPKey != nil AND installmentPKey != $0 OR (type == 3 AND (transferType == 4 OR transferType == 5 OR transferType == 6)))', '');
        installmentRecords = Array.from(rows, recordDetail);
      }
      let templatesList = [];
      let templateItem = null;
      if ((request.includeTemplates || request.templateId !== undefined) && hasModel('ICTempleteModel')) {
        templatesList = Array.from(realm.objects('ICTempleteModel'), templateDetail);
        if (request.templateId !== undefined) {
          templateItem = templatesList.find(t => t.id === request.templateId) || null;
        }
      }
      return {books: allBooks, categories: allCategories,
        accounts: allAccounts,
        record: recordItem, claimGroup, refundGroup, feePair, combinationGroup, batchRecords,
        budgets: budgetsList, budget: budgetItem, book: bookItem,
        regularPlans, regularPlan: regularItem, installmentRecords, templates: templatesList, template: templateItem,
        existingRecordPkeys, existingRefundKeys,
        account: accountItem, touchRecord, anchors, latestAnchorsByAccount, accountRefs, accountTemplateRefs, currencyRates,
        futureRecordCount, futureAnchorCount,
        savings: allSavings,
        saving: savingItem, savingRefs,
        tags: allTags, tagGroups: allTagGroups,
        tag: tagItem, tagRefs, tagGroup: tagGroupItem, category: categoryItem, categoryRefs,
        templateRefs, budgetRefs, recordMap, assetGroups: Array.from(realm.objects('ICAssetGroupModel'), assetGroupRef),
        sortRows: Array.from(realm.objects('ICAssetSortModel')).filter(row => row.modelType === 0).map(sortRowRef)};
    }
    case 'records': {
      let rows = realm.objects('ICRecordModel').filtered('status == 0 OR status == 1');
      let resolvedBookId = null;
      if (!request.allBooks) {
        const targetBookId = request.book !== undefined ? resolveActiveBook(request.book).id : request.bookId;
        resolvedBookId = targetBookId;
        if (targetBookId === 'default') {
          rows = rows.filtered('mutipleBookPkey == nil OR mutipleBookPkey == ""');
        } else {
          rows = rows.filtered('mutipleBookPkey == $0', targetBookId);
        }
      }
      if (request.currency !== undefined) rows = rows.filtered('currency == $0', request.currency);
      if (request.fromEpochMs != null) rows = rows.filtered('timestamp >= $0', request.fromEpochMs);
      if (request.toEpochMs != null) rows = rows.filtered('timestamp < $0', request.toEpochMs);
      rows = rows.sorted([['timestamp', true], ['pKey', false]]);
      const payload = {items: rows.slice(request.offset, request.offset + request.limit).map(record),
        total: rows.length, offset: request.offset, limit: request.limit};
      if (request.book !== undefined) payload.resolvedBookId = resolvedBookId;
      return payload;
    }
  }
}
function main() {
  let realm, Realm;
  try {
    const file = validatePath(process.argv[2]);
    const request = JSON.parse(fs.readFileSync(0, 'utf8'));
    validateRequest(request);
    Realm = require('realm');
    realm = new Realm({path: file});
    validateSchema(realm);
    realm.close();
    realm = new Realm({path: file, readOnly: true});
    const data = query(realm, request);
    console.log(JSON.stringify({schemaVersion: realm.schemaVersion, data}));
  } catch (error) {
    const known = ['UNSAFE_SNAPSHOT', 'INVALID_QUERY', 'SCHEMA_UNSUPPORTED', 'NOT_FOUND', 'AMBIGUOUS'];
    const code = error.code === 'MODULE_NOT_FOUND' ? 'DEPENDENCY_MISSING' :
      error.code === 'ERR_DLOPEN_FAILED' ? 'DEPENDENCY_UNAVAILABLE' :
      known.includes(error.code) ? error.code : 'READER_FAILED';
    console.error(JSON.stringify({code, message: String(error.message).slice(0, 1000)}));
    process.exitCode = 1;
  } finally {
    if (realm && !realm.isClosed) realm.close();
    if (Realm) Realm.shutdown();
  }
}
if (require.main === module) main();
module.exports = {validatePath, validateRequest, validateSchema, CONTEXT_PROPERTIES, SCHEMAS};
