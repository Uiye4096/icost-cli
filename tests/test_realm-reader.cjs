'use strict';
// Only synthetic data in private temporary directories. Never touches iCost.app or its database.
const {test, before, after} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const {spawnSync} = require('node:child_process');
const {validatePath, validateRequest, validateSchema, CONTEXT_PROPERTIES, SCHEMAS} = require('../src/realm-reader.cjs');
const Realm = require('realm');
const SCHEMA = 25101000101;
const SCHEMA_48 = 26081900101;
const start = 1793635200000;
let directory, file;
const schemas = [
  {name: 'ICAssetModel', primaryKey: 'pKey', properties: {
    pKey: 'string', accountName: 'string', currency: 'string?', price: 'string?', status: 'int',
    isArchieve: 'bool', isHidden: 'bool', noUsedToRecord: 'bool', accountType: 'int', depositType: 'int', preferBookKey: 'string?',
    classifyName: 'string?', iconColorHex: 'string?', groupId: 'string?',
    isNoCount: 'bool', isHiddenCount: 'bool', borrowStartTp: 'double', borrowEndTp: 'double', remark: 'string?',
    modifyTp: 'double', syncStatus: 'int', timestamp: 'double',
  }},
  {name: 'ICMutipleBookModel', primaryKey: 'pKey', properties: {
    pKey: 'string', title: 'string', currency: 'string?', status: 'int', isArchived: 'bool',
  }},
  {name: 'ICRecordTypeModelV2', primaryKey: 'pKey', properties: {
    pKey: 'string', title: 'string', bookId: 'string', type: 'int', level: 'int', status: 'int',
    isDeleted: 'bool', isArchived: 'bool', releatedTypePkey: 'string?', imageName: 'string',
    index: 'int', iconColorHex: 'string?', iconStyle: 'int', isDefault: 'int', customIconUrl: 'string?',
    timestamp: 'double', modifyTp: 'double', syncStatus: 'int',
  }},
  {name: 'ICRecordModel', primaryKey: 'pKey', properties: {
    pKey: 'string', mutipleBookPkey: 'string?', typePkey: 'string?', price: 'string?', currency: 'string?',
    type: 'int', status: 'int', remark: 'string?', accountID: 'string?', fromAccountID: 'string?', toAccountID: 'string?',
    isNotCountOutcome: 'bool', isNoCountBudget: 'bool', timestamp: 'double', modifyTp: 'double',
    syncStatus: 'int', typeIconTitle: 'string?', typeIconName: 'string?', rates: 'string?',
    tagKeys: 'string?', locationName: 'string?', locationShortName: 'string?', locationInfo: 'string?',
    ...Object.fromEntries(Object.entries(CONTEXT_PROPERTIES).map(([name, type]) => [name, type === 'string' ? 'string?' : type])),
  }},
  {name: 'ICCurrencyModel', primaryKey: 'pKey', properties: {
    pKey: 'string', identifier: 'string?', defaultRates: 'string?', timestamp: 'double',
  }},
  {name: 'ICRecordTagModel', primaryKey: 'pKey', properties: {
    pKey: 'string?', modifyTp: 'double', syncStatus: 'int', status: 'int', timestamp: 'double',
    title: 'string?', index: 'int', groupId: 'string?', colorhex: 'string?', isArchived: 'bool',
  }},
  {name: 'ICRecordTagGroupModel', primaryKey: 'pKey', properties: {
    pKey: 'string?', modifyTp: 'double', syncStatus: 'int', status: 'int', timestamp: 'double',
    title: 'string?', index: 'int', isArchived: 'bool',
  }},
  {name: 'ICAssetSortModel', primaryKey: 'pKey', properties: {
    pKey: 'string?', modifyTp: 'double', syncStatus: 'int', status: 'int', timestamp: 'double',
    accountIDs: 'data?', bookAccountIDsJson: 'string?', modelType: 'int',
  }},
  {name: 'ICAssetGroupModel', primaryKey: 'pKey', properties: {
    pKey: 'string?', modifyTp: 'double', syncStatus: 'int', status: 'int', timestamp: 'double',
    title: 'string?', bookId: 'string?', isCommon: 'bool',
  }},
  {name: 'PSRegularAccountingModel', primaryKey: 'pKey', properties: {
    pKey: 'string', tagKeys: 'string?',
  }},
  {name: 'ICSavingRecordModel', primaryKey: 'pKey', properties: {
    pKey: 'string?', modifyTp: 'double', syncStatus: 'int', status: 'int', timestamp: 'double',
    planName: 'string?', iconName: 'string?', iconColorHex: 'string?', iconStyle: 'int',
    planType: 'int', startTp: 'double', endTp: 'double', cycleType: 'int',
    depositPrice: 'string?', currency: 'string?', continuousTime: 'string?', targetPrice: 'string?',
    savedPrice: 'string?', enableTransfer: 'bool', startPrice: 'string?', deltaPrice: 'string?',
    relatedJson: 'string?', clickjs: 'string?', isArchived: 'bool',
  }},
];
function record(id, changes = {}) {
  const context = Object.fromEntries(Object.entries(CONTEXT_PROPERTIES).map(([name, type]) =>
    [name, type === 'string' ? null : type === 'bool' ? false : 0]));
  return {...context, pKey: id, mutipleBookPkey: 'book-1', typePkey: 'cat-1', price: '0.01', currency: 'CNY',
    type: 0, status: 0, remark: '', accountID: null, fromAccountID: null, toAccountID: null,
    isNotCountOutcome: true, isNoCountBudget: true, timestamp: start + 100000, modifyTp: 1793635200000,
    syncStatus: 1, typeIconTitle: 'fixture', typeIconName: 'icon-fixture', rates: '{"CNY":{"CNY":1}}',
    tagKeys: null, locationName: null, locationShortName: null, locationInfo: null, ...changes};
}
function read(request, source = file) {
  const result = spawnSync(process.execPath, [path.join(__dirname, '..', 'src', 'realm-reader.cjs'), source],
    {input: JSON.stringify(request), encoding: 'utf8', timeout: 15000, maxBuffer: 10 * 1024 * 1024});
  assert.equal(result.error, undefined);
  assert.equal(result.status, 0, result.stderr);
  return JSON.parse(result.stdout);
}
before(() => {
  directory = fs.mkdtempSync(path.join(os.tmpdir(), 'icost-cli-'));
  fs.chmodSync(directory, 0o700);
  file = path.join(directory, 'snapshot.realm');
  const realm = new Realm({path: file, schema: schemas, schemaVersion: SCHEMA});
  realm.write(() => {
    for (const changes of [{pKey: 'account-1'}, {pKey: 'account-2', isHidden: true, currency: 'USD', preferBookKey: 'book-1,other'},
      {pKey: 'account-3', isArchieve: true}, {pKey: 'account-4', status: 0, currency: 'JPY'}]) {
      realm.create('ICAssetModel', {accountName: 'fixture-account', currency: 'CNY', price: '123.45', preferBookKey: null,
        status: 1, isArchieve: false, isHidden: false, noUsedToRecord: false,
        isNoCount: false, isHiddenCount: false, borrowStartTp: 0, borrowEndTp: 0, remark: '',
        classifyName: '其他银行', iconColorHex: '', groupId: null,
        accountType: 0, depositType: 0, modifyTp: 1793635200000, syncStatus: 1, timestamp: 0, ...changes});
    }
    for (const row of [
      {pKey: 'book-1', title: 'active', currency: 'CNY', status: 0, isArchived: false},
      {pKey: 'book-2', title: 'archived', currency: 'USD', status: 0, isArchived: true},
      {pKey: 'book-3', title: 'deleted', currency: null, status: 2, isArchived: false},
      {pKey: 'book-4', title: 'status-one', currency: 'CNY', status: 1, isArchived: false},
      {pKey: 'book-5', title: 'status-one-archived', currency: 'CNY', status: 1, isArchived: true},
    ]) realm.create('ICMutipleBookModel', row);
    for (const change of [{pKey: 'cat-1'}, {pKey: 'cat-2', isDeleted: true},
      {pKey: 'cat-3', isArchived: true}, {pKey: 'cat-4', status: 1},
      {pKey: 'cat-5', bookId: 'other'}, {pKey: 'cat-6', status: 2},
      {pKey: 'cat-b4', bookId: 'book-4', status: 1}]) {
      realm.create('ICRecordTypeModelV2', {title: 'fixture', bookId: 'book-1', type: 0, level: 1,
        status: 0, isDeleted: false, isArchived: false, releatedTypePkey: null, imageName: 'icon-fixture',
        index: 0, iconColorHex: null, iconStyle: 0, isDefault: 0, customIconUrl: null,
        timestamp: 0, modifyTp: 0, syncStatus: 1, ...change});
    }
    for (const row of [
      {pKey: 'tag-active-0', title: 'tag-zero', groupId: null, index: 0, colorhex: null, isArchived: false, status: 0, syncStatus: 1, modifyTp: 0, timestamp: 0},
      {pKey: 'tag-active-1', title: 'tag-one', groupId: null, index: 1, colorhex: null, isArchived: false, status: 1, syncStatus: 1, modifyTp: 0, timestamp: 0},
      {pKey: 'tag-archived-1', title: 'tag-archived', groupId: null, index: 2, colorhex: null, isArchived: true, status: 1, syncStatus: 1, modifyTp: 0, timestamp: 0},
    ]) realm.create('ICRecordTagModel', row);
    for (const row of [
      {pKey: 'tag-group-0', title: 'group-zero', index: 0, isArchived: false, status: 0, syncStatus: 1, modifyTp: 0, timestamp: 0},
      {pKey: 'tag-group-1', title: 'group-one', index: 1, isArchived: false, status: 1, syncStatus: 1, modifyTp: 0, timestamp: 0},
    ]) realm.create('ICRecordTagGroupModel', row);
    for (const row of [
      {pKey: 'asset-group-0', title: 'AssetGroupZero', bookId: null, isCommon: true, status: 0, syncStatus: 1, modifyTp: 0, timestamp: 0},
      {pKey: 'asset-group-1', title: 'AssetGroupOne', bookId: null, isCommon: true, status: 1, syncStatus: 1, modifyTp: 0, timestamp: 0},
    ]) realm.create('ICAssetGroupModel', row);
    for (const row of [
      {pKey: 'sort-0', modelType: 0, status: 0, accountIDs: null, bookAccountIDsJson: '{}', syncStatus: 1, modifyTp: 0, timestamp: 0},
      {pKey: 'sort-1', modelType: 0, status: 1, accountIDs: null, bookAccountIDsJson: '{}', syncStatus: 1, modifyTp: 0, timestamp: 0},
      {pKey: 'sort-2', modelType: 1, status: 1, accountIDs: null, bookAccountIDsJson: null, syncStatus: 1, modifyTp: 0, timestamp: 0},
    ]) realm.create('ICAssetSortModel', row);
    for (const row of [record('r0', {timestamp: 0}),
      record('r1', {remark: 'icost-cli:request-1\nnote +#'}),
      record('r2', {timestamp: start + 86400000, type: 1, currency: 'USD', price: '7.50', accountID: 'account-x',
        refundPrice: '1.20', refundStatusType: 7, claimStatusType: 9, feePrice: '0.50',
        totalInstallmentCount: 12, currentInstallmentIndex: 2, isNotCountAsset: true}),
      record('r3', {status: 2}), record('r4', {mutipleBookPkey: 'other'}),
      record('r5', {timestamp: start, remark: 'icost-cli:request-10'}),
      record('r6', {status: 1, timestamp: start - 1000, remark: 'icost-cli:status-one'}),
      record('r7', {status: 2, remark: 'icost-cli:status-deleted'}),
      record('r8', {status: 3, remark: 'icost-cli:status-unknown'}),
      record('r9', {mutipleBookPkey: 'other', typePkey: null, accountID: 'account-1', price: '5.25',
        status: 1, timestamp: start + 3 * 86400000}),
      record('r10', {mutipleBookPkey: null, typePkey: null, type: 2, price: '10', accountID: 'account-1',
        status: 1, timestamp: start - 200000, remark: 'Adjust the amount to 10'}),
      record('r11', {mutipleBookPkey: null, typePkey: null, type: 2, price: '20', accountID: 'account-1',
        status: 1, timestamp: start - 100000, remark: 'Adjust the amount to 20'}),
    ]) realm.create('ICRecordModel', row);
    realm.create('ICCurrencyModel', {pKey: 'currency-old', identifier: 'CNY', defaultRates: '{"usd":0.1}', timestamp: 1});
    realm.create('ICCurrencyModel', {pKey: 'currency-new', identifier: 'CNY', defaultRates: '{"usd":0.25}', timestamp: 2});
  });
  realm.close();
  fs.chmodSync(file, 0o600);
});
after(() => {
  Realm.shutdown();
  if (directory) fs.rmSync(directory, {recursive: true, force: true});
});

test('rejects live-like, outside-temp, symbolic-link and hard-link paths', () => {
  assert.throws(() => validatePath(__filename));
  const link = path.join(directory, 'link.realm');
  fs.symlinkSync(file, link);
  assert.throws(() => validatePath(link));
  fs.unlinkSync(link);
  const alias = directory + '-alias';
  fs.symlinkSync(directory, alias);
  try { assert.throws(() => validatePath(path.join(alias, 'snapshot.realm'))); }
  finally { fs.unlinkSync(alias); }
  const hard = path.join(directory, 'hard.realm');
  fs.linkSync(file, hard);
  try { assert.throws(() => validatePath(file)); }
  finally { fs.unlinkSync(hard); }
  assert.equal(validatePath(file), fs.realpathSync(file));
});
test('rejects invalid actions, unbounded queries and nonnumeric dates', () => {
  assert.throws(() => validateRequest({action: 'write'}));
  for (const change of [{limit: 0}, {limit: 501}, {offset: -1}, {fromEpochMs: 'yesterday'}]) {
    assert.throws(() => validateRequest({action: 'records', bookId: 'book-1', limit: 20, offset: 0, ...change}));
  }
});
test('only active books (status 0 or 1) and undeleted, unarchived categories are projected', () => {
  const books = read({action: 'books'}).data.items;
  assert.deepEqual(books.map(row => row.id), ['default', 'book-1', 'book-4']);
  assert.deepEqual(books.map(row => row.status), [0, 0, 1]);
  assert.equal(books[0].isBuiltinDefault, true);
  assert.equal(books[0].name, 'default');
  assert.equal(books[1].isBuiltinDefault, false);
  const allBooks = read({action: 'books', includeArchived: true}).data.items;
  assert.deepEqual(allBooks.map(row => row.id), ['default', 'book-1', 'book-2', 'book-4', 'book-5']);
  assert.ok(!allBooks.some(row => row.status === 2));
  assert.deepEqual(read({action: 'categories', bookId: 'book-1'}).data.items.map(row => row.id), ['cat-1', 'cat-4']);
  assert.deepEqual(read({action: 'categories', bookId: 'book-4'}).data.items.map(row => row.id), ['cat-b4']);
});
test('accounts expose raw price and all names remain visible to write preflight', () => {
  const accounts = read({action: 'accounts'}).data.items;
  assert.deepEqual(accounts.map(row => row.id), ['account-1']);
  assert.equal(accounts[0].rawPrice, '123.45');
  assert.equal(accounts[0].status, 1);
  assert.equal(accounts[0].preferBookKey, null);
  const catalog = read({action: 'catalog'}).data;
  assert.equal(catalog.accounts.length, 4);
  assert.equal(catalog.categories.length, 7);
  const context = read({action: 'context', book: 'active', marker: 'icost-cli:request-1'}).data;
  assert.equal(context.accounts.length, 4);
  assert.equal(context.categories.length, 5);
  const statusOne = read({action: 'context', book: 'status-one', marker: 'icost-cli:request-1'}).data;
  assert.deepEqual(statusOne.categories.map(c => c.id), ['cat-b4']);
  const deleted = read({action: 'context', book: 'deleted', marker: 'icost-cli:request-1'}).data;
  assert.deepEqual(deleted.categories, []);
});
test('account inactive inclusion and original-currency filters do not reuse record status', () => {
  assert.equal(read({action: 'accounts', includeInactive: true}).data.items.length, 4);
  assert.equal(read({action: 'accounts', currency: 'USD'}).data.items.length, 0);
  const hidden = read({action: 'accounts', includeInactive: true, currency: 'USD'}).data.items;
  assert.deepEqual(hidden.map(row => row.id), ['account-2']);
  assert.equal(hidden[0].preferBookKey, 'book-1,other');
  assert.deepEqual(read({action: 'accounts', includeInactive: true, currency: 'JPY'}).data.items.map(row => row.id), ['account-4']);
  assert.throws(() => validateRequest({action: 'accounts', includeInactive: 'false'}));
  assert.throws(() => validateRequest({action: 'accounts', currency: 'usd'}));
  assert.throws(() => validateRequest({action: 'accounts', currency: ''}));
});
test('original currency is filtered before pagination and total, without modifying amounts', () => {
  const data = read({action: 'records', bookId: 'book-1', currency: 'USD', limit: 1, offset: 0}).data;
  assert.equal(data.total, 1);
  assert.deepEqual(data.items.map(row => row.id), ['r2']);
  assert.equal(data.items[0].amount, '7.50');
  assert.equal(read({action: 'records', bookId: 'book-1', currency: 'JPY', limit: 20, offset: 0}).data.total, 0);
});
test('record filtering excludes deleted rows and applies book and half-open local-day epochs', () => {
  const result = read({action: 'records', bookId: 'book-1', limit: 2, offset: 0,
    fromEpochMs: start, toEpochMs: start + 86400000});
  assert.equal(result.schemaVersion, SCHEMA);
  assert.deepEqual(result.data.items.map(row => row.id), ['r1', 'r5']);
  assert.equal(result.data.total, 2);
  const page = read({action: 'records', bookId: 'book-1', limit: 1, offset: 1,
    fromEpochMs: start, toEpochMs: start + 86400000});
  assert.deepEqual(page.data.items.map(row => row.id), ['r5']);
});
test('zero epoch is a real inclusive boundary rather than an absent date filter', () => {
  const data = read({action: 'records', bookId: 'book-1', limit: 20, offset: 0,
    fromEpochMs: 0, toEpochMs: 1}).data;
  assert.deepEqual(data.items.map(row => row.id), ['r0']);
});
test('preserves string money, raw income type, account and currency without aggregating', () => {
  const row = read({action: 'records', bookId: 'book-1', limit: 1, offset: 0}).data.items[0];
  assert.equal(row.id, 'r2');
  assert.equal(row.amount, '7.50');
  assert.equal(row.type, 1);
  assert.equal(row.currency, 'USD');
  assert.equal(row.accountId, 'account-x');
});
test('marker lookup finds changed notes but never matches a longer request ID', () => {
  const data = read({action: 'context', bookId: 'book-1', marker: 'icost-cli:request-1'}).data;
  assert.equal(data.matchCount, 1);
  assert.equal(data.records[0].id, 'r1');
  assert.equal(data.books.length, 6); // Includes built-in default + inactive names for conservative write collision checks.
  assert.equal(data.categories.length, 5);
});
test('status one records are listed and found by marker; deleted and unknown statuses are excluded', () => {
  const rows = read({action: 'records', bookId: 'book-1', limit: 20, offset: 0}).data.items;
  assert.ok(rows.some(row => row.id === 'r6' && row.status === 1));
  assert.ok(!rows.some(row => ['r3', 'r7', 'r8'].includes(row.id)));
  const context = read({action: 'context', bookId: 'book-1', marker: 'icost-cli:status-one'}).data;
  assert.equal(context.matchCount, 1);
  assert.equal(context.records[0].id, 'r6');
  for (const marker of ['icost-cli:status-deleted', 'icost-cli:status-unknown']) {
    assert.equal(read({action: 'context', bookId: 'book-1', marker}).data.matchCount, 0);
  }
});
test('same version with a missing or mistyped required property is rejected', () => {
  const realm = new Realm({path: file, readOnly: true});
  try {
    const schema = realm.schema;
    const malformed = structuredClone(schema);
    malformed.find(model => model.name === 'ICRecordModel').properties.price.type = 'double';
    assert.throws(() => validateSchema({schemaVersion: SCHEMA, schema: malformed}), /price/);
    malformed.find(model => model.name === 'ICRecordModel').properties.price.type = 'string';
    delete malformed.find(model => model.name === 'ICRecordModel').properties.timestamp;
    assert.throws(() => validateSchema({schemaVersion: SCHEMA, schema: malformed}), /timestamp/);
  } finally { realm.close(); }
});
test('accepts both iCost 4.7.x and 4.8.x schemas and validates the 4.8 optional field', () => {
  assert.deepEqual(SCHEMAS, [SCHEMA, SCHEMA_48]);
  const realm = new Realm({path: file, readOnly: true});
  try {
    const schema47 = structuredClone(realm.schema);
    assert.doesNotThrow(() => validateSchema({schemaVersion: SCHEMA, schema: schema47}));
    const schema48 = structuredClone(realm.schema);
    schema48.find(model => model.name === 'ICAssetSortModel').properties.regularAccountingIDs = {type: 'data', optional: true};
    assert.doesNotThrow(() => validateSchema({schemaVersion: SCHEMA_48, schema: schema48}));
    const malformed = structuredClone(schema48);
    malformed.find(model => model.name === 'ICAssetSortModel').properties.regularAccountingIDs.type = 'string';
    assert.throws(() => validateSchema({schemaVersion: SCHEMA_48, schema: malformed}), /regularAccountingIDs/);
    assert.throws(() => validateSchema({schemaVersion: 99, schema: schema47}), /icost update/);
  } finally { realm.close(); }
});
test('opens a disposable synthetic iCost 4.8 schema 26081900101 database', () => {
  const other = fs.mkdtempSync(path.join(os.tmpdir(), 'icost-cli-'));
  fs.chmodSync(other, 0o700);
  const target = path.join(other, 'snapshot.realm');
  try {
    const schema48 = schemas.map(model => model.name === 'ICAssetSortModel'
      ? {...model, properties: {...model.properties, regularAccountingIDs: 'data?'}} : model);
    const realm = new Realm({path: target, schema: schema48, schemaVersion: SCHEMA_48});
    realm.write(() => {
      realm.create('ICMutipleBookModel', {pKey: 'book-1', title: 'active', currency: 'CNY', status: 0, isArchived: false});
      realm.create('ICAssetSortModel', {pKey: 'sort-1', modifyTp: 0, syncStatus: 1, status: 0, timestamp: 0,
        accountIDs: null, bookAccountIDsJson: '{}', modelType: 0, regularAccountingIDs: Buffer.from([1, 2, 3])});
    });
    realm.close();
    fs.chmodSync(target, 0o600);
    const result = read({action: 'doctor'}, target);
    assert.equal(result.schemaVersion, SCHEMA_48);
    assert.equal(result.data.modelsCount, schema48.length);
    assert.equal(result.data.realmReadable, true);
  } finally { fs.rmSync(other, {recursive: true, force: true}); }
});
test('financial context is preserved as raw values without totals or enum inference', () => {
  const context = read({action: 'records', bookId: 'book-1', limit: 1, offset: 0}).data.items[0].financialContext;
  assert.equal(context.refundPrice, '1.20');
  assert.equal(context.refundStatusType, 7);
  assert.equal(context.claimStatusType, 9);
  assert.equal(context.feePrice, '0.50');
  assert.equal(context.totalInstallmentCount, 12);
  assert.equal(context.currentInstallmentIndex, 2);
  assert.equal(context.isNotCountAsset, true);
  assert.equal(Object.keys(context).length, 27);
});
test('large JSON output is drained completely before the native runtime shuts down', () => {
  const other = fs.mkdtempSync(path.join(os.tmpdir(), 'icost-cli-'));
  fs.chmodSync(other, 0o700);
  const target = path.join(other, 'snapshot.realm');
  try {
    const realm = new Realm({path: target, schema: schemas, schemaVersion: SCHEMA});
    realm.write(() => {
      for (let index = 0; index < 100; index++) {
        realm.create('ICRecordModel', record(`bulk-${index}`, {remark: '中'.repeat(2000)}));
      }
    });
    realm.close();
    fs.chmodSync(target, 0o600);
    const data = read({action: 'records', bookId: 'book-1', limit: 500, offset: 0}, target).data;
    assert.equal(data.items.length, 100);
    assert.equal(data.items[99].remark.length, 2000);
  } finally { fs.rmSync(other, {recursive: true, force: true}); }
});
test('unsupported schema is refused on a disposable synthetic database', () => {
  const other = fs.mkdtempSync(path.join(os.tmpdir(), 'icost-cli-'));
  fs.chmodSync(other, 0o700);
  const target = path.join(other, 'snapshot.realm');
  try {
    const realm = new Realm({path: target, schema: schemas, schemaVersion: 99});
    realm.close();
    fs.chmodSync(target, 0o600);
    const result = spawnSync(process.execPath, [path.join(__dirname, '..', 'src', 'realm-reader.cjs'), target],
      {input: '{"action":"doctor"}', encoding: 'utf8', timeout: 15000});
    assert.equal(result.status, 1);
    const failure = JSON.parse(result.stderr);
    assert.equal(failure.code, 'SCHEMA_UNSUPPORTED');
    assert.match(failure.message, /icost update/);
    assert.match(failure.message, /brew upgrade Uiye4096\/tap\/icost-cli/);
    assert.match(failure.message, /https:\/\/github\.com\/Uiye4096\/icost-cli\/issues/);
    assert.match(failure.message, /icost doctor --json/);
  } finally { fs.rmSync(other, {recursive: true, force: true}); }
});

test('finance exports one bounded all-book snapshot including orphan book references', () => {
  for (const request of [{action:'finance'}, {action:'finance',fromEpochMs:0,toEpochMs:368*86400000},
    {action:'finance',fromEpochMs:start,toEpochMs:start}]) assert.throws(()=>validateRequest(request));
  const result=read({action:'finance',fromEpochMs:start-1000,toEpochMs:start+86400000}).data;
  assert.deepEqual(result.records.map(r=>r.id),['r1','r4','r5','r6']);
  assert.equal(result.total,4);
  assert.equal(result.books.length,6);
  assert.equal(result.categories.length,7);
  assert.equal(result.accounts.length,4);
});

test('recordLookup reads any status and type=2 anchors while lists keep excluding them', () => {
  const deleted = read({action: 'recordLookup', recordId: 'r3'}).data.item;
  assert.equal(deleted.id, 'r3');
  assert.equal(deleted.status, 2);
  const anchor = read({action: 'recordLookup', recordId: 'r11'}).data.item;
  assert.equal(anchor.type, 2);
  assert.equal(anchor.bookId, null);
  assert.equal(anchor.categoryId, null);
  assert.equal(anchor.syncStatus, 1);
  assert.equal(read({action: 'recordLookup', recordId: 'missing'}).data.item, null);
  assert.throws(() => validateRequest({action: 'recordLookup'}));
  assert.throws(() => validateRequest({action: 'recordLookup', recordId: ''}));
  assert.throws(() => validateRequest({action: 'recordLookup', recordId: 'x'.repeat(513)}));
});
test('accountLookup returns raw account state and the latest related active record', () => {
  const data = read({action: 'accountLookup', accountId: 'account-1'}).data;
  assert.equal(data.item.id, 'account-1');
  assert.equal(data.item.title, 'fixture-account');
  assert.equal(data.item.rawPrice, '123.45');
  assert.equal(data.item.modifyTp, 1793635200000);
  assert.equal(data.item.syncStatus, 1);
  assert.deepEqual(data.touchRecord, {id: 'r9', price: '5.25', modifyTp: 1793635200000, syncStatus: 1, status: 1});
  assert.equal(read({action: 'accountLookup', accountId: 'missing'}).data.item, null);
  assert.throws(() => validateRequest({action: 'accountLookup'}));
  assert.throws(() => validateRequest({action: 'accountLookup', accountId: 'x'.repeat(513)}));
});
test('accountAnchors lists type=2 rows newest first with a bounded limit', () => {
  assert.deepEqual(read({action: 'accountAnchors', accountId: 'account-1'}).data.items.map(r => r.id), ['r11', 'r10']);
  assert.deepEqual(read({action: 'accountAnchors', accountId: 'account-1', limit: 1}).data.items.map(r => r.id), ['r11']);
  assert.deepEqual(read({action: 'accountAnchors', accountId: 'missing'}).data.items, []);
  assert.throws(() => validateRequest({action: 'accountAnchors'}));
  for (const limit of [0, 21, 1.5, '5']) assert.throws(() => validateRequest({action: 'accountAnchors', accountId: 'account-1', limit}));
});
test('currencyRates exposes the newest CNY defaultRates row', () => {
  const data = read({action: 'currencyRates'}).data;
  assert.equal(data.base, 'CNY');
  assert.deepEqual(data.rates, {usd: 0.25});
  assert.equal(data.sourceModelId, 'currency-new');
});

test('writeContext returns one consistent snapshot for record and account policy', () => {
  const r = read({action: 'writeContext', recordId: 'r1', accountId: 'account-1'}).data;
  assert.equal(r.record.id, 'r1');
  assert.equal(r.record.categoryIconTitle, 'fixture');
  assert.equal(r.record.categoryIconName, 'icon-fixture');
  assert.equal(r.account.id, 'account-1');
  assert.equal(r.touchRecord.id, 'r9');
  assert.deepEqual(r.anchors.map(x => x.id), ['r11', 'r10']);
  assert.deepEqual(r.sortRows.map(x => x.id), ['sort-0', 'sort-1']);
  assert.equal(r.currencyRates.rates.usd, 0.25);
  assert.equal(r.accounts.length, 4);
  assert.equal(r.accounts[0].modifyTp, 1793635200000);
  assert.equal(r.categories.find(c => c.id === 'cat-1').iconName, 'icon-fixture');
  assert.equal(read({action: 'writeContext', recordId: 'missing'}).data.record, null);
  assert.throws(() => validateRequest({action: 'writeContext', recordId: ''}));
  assert.throws(() => validateRequest({action: 'writeContext', accountId: 5}));
});

test('savings and debts read actions expose saving plans and borrow/lend accounts', () => {
  const sav = read({action: 'savings'}).data;
  assert.deepEqual(sav.items, []);
  const debts = read({action: 'debts'}).data;
  assert.deepEqual(debts.accounts, []);
  assert.deepEqual(debts.records, []);
});

test('fullAudit and writeContext claimId return full active history and claim groups', () => {
  const audit = read({action: 'fullAudit'}).data;
  assert.equal(audit.total, audit.records.length);
  assert.ok(!audit.records.some(r => r.status === 2 || r.status === 3));
  assert.equal(audit.currencyRates.rates.usd, 0.25);
  assert.ok(Array.isArray(audit.regularPlans));
  const wc = read({action: 'writeContext', claimId: 'missing-claim'}).data;
  assert.deepEqual(wc.claimGroup, []);
  assert.equal(wc.latestAnchorsByAccount['account-1'].id, 'r11');
  const fin = read({action: 'finance', fromEpochMs: start - 1000, toEpochMs: start + 86400000}).data;
  assert.ok(fin.records.every(r => 'syncStatus' in r && 'categoryIconTitle' in r && 'categoryIconName' in r));
  assert.throws(() => validateRequest({action: 'writeContext', claimId: ''}));
});

test('books includeArchived, budgets, and v0.9 writeContext selectors work safely', () => {
  const allBooks = read({action: 'books', includeArchived: true}).data.items;
  assert.deepEqual(allBooks.map(b => b.id), ['default', 'book-1', 'book-2', 'book-4', 'book-5']);
  const budgets = read({action: 'budgets'}).data;
  assert.deepEqual(budgets.items, []);
  const wc = read({action: 'writeContext', batchId: 'request-1', bookId: 'book-2', refundKey: 'missing', feeKey: 'missing', includeRecordPkeys: true}).data;
  assert.equal(wc.book.id, 'book-2');
  assert.deepEqual(wc.batchRecords.map(r => r.id), ['r1']);
  assert.deepEqual(wc.refundGroup, []);
  assert.deepEqual(wc.feePair, []);
  assert.ok(Array.isArray(wc.existingRecordPkeys) && wc.existingRecordPkeys.includes('r3') && wc.existingRecordPkeys.includes('r7'));
  assert.ok(Array.isArray(wc.existingRefundKeys));
  assert.throws(() => validateRequest({action: 'books', includeArchived: 'yes'}));
  assert.throws(() => validateRequest({action: 'writeContext', batchId: ''}));
  assert.throws(() => validateRequest({action: 'writeContext', includeRecordPkeys: 'yes'}));
});

test('v1.0 regularPlans, templates, images, systemTables and writeContext selectors work safely', () => {
  const rp = read({action: 'regularPlans'}).data;
  assert.ok(Array.isArray(rp.items) && Array.isArray(rp.installmentRecords));
  const tpl = read({action: 'templates'}).data;
  assert.deepEqual(tpl.items, []);
  const img = read({action: 'images'}).data;
  assert.deepEqual(img.imageModels, []);
  assert.deepEqual(img.records, []);
  const sys = read({action: 'systemTables'}).data;
  assert.ok(Array.isArray(sys.tableCounts) && sys.tableCounts.length >= 10);
  const wc = read({action: 'writeContext', combinationId: 'r1', regularId: 'missing', templateId: 'missing',
    includeRegularPlans: true, includeTemplates: true}).data;
  assert.deepEqual(wc.combinationGroup.map(r => r.id), ['r1']);
  assert.equal(wc.regularPlan, null);
  assert.equal(wc.template, null);
  assert.throws(() => validateRequest({action: 'writeContext', combinationId: ''}));
  assert.throws(() => validateRequest({action: 'writeContext', includeRegularPlans: 'yes'}));
  assert.throws(() => validateRequest({action: 'writeContext', includeTemplates: 'yes'}));
});


test('tags and asset groups keep both active status values and protect sort-row protocol semantics', () => {
  const tags = read({action: 'tags'}).data;
  assert.deepEqual(tags.tags.map(t => [t.id, t.status]).sort(), [
    ['tag-active-0', 0], ['tag-active-1', 1], ['tag-archived-1', 1],
  ]);
  assert.deepEqual(tags.groups.map(g => [g.id, g.status]).sort(), [
    ['tag-group-0', 0], ['tag-group-1', 1],
  ]);
  assert.equal(tags.summary.activeTags, 2);
  const groups = read({action: 'assetGroups'}).data.items;
  assert.deepEqual(groups.map(g => [g.id, g.status]).sort(), [
    ['asset-group-0', 0], ['asset-group-1', 1],
  ]);
  const wc = read({action: 'writeContext'}).data;
  assert.deepEqual(wc.sortRows.map(row => [row.id, row.modelType, row.status]), [
    ['sort-0', 0, 0], ['sort-1', 0, 1],
  ]);
});

test('builtin default book projects ICMutipleBookDefaultStyleModel, null/empty categories & records, and allBooks queries', () => {
  const other = fs.mkdtempSync(path.join(os.tmpdir(), 'icost-cli-'));
  fs.chmodSync(other, 0o700);
  const target = path.join(other, 'snapshot.realm');
  try {
    const defSchemas = [
      ...schemas.filter(s => s.name !== 'ICRecordTypeModelV2'),
      {name: 'ICRecordTypeModelV2', primaryKey: 'pKey', properties: {
        pKey: 'string', title: 'string', bookId: 'string?', type: 'int', level: 'int', status: 'int',
        isDeleted: 'bool', isArchived: 'bool', releatedTypePkey: 'string?', imageName: 'string',
        index: 'int', iconColorHex: 'string?', iconStyle: 'int', isDefault: 'int', customIconUrl: 'string?',
        timestamp: 'double', modifyTp: 'double', syncStatus: 'int',
      }},
      {name: 'ICMutipleBookDefaultStyleModel', primaryKey: 'pKey', properties: {
        pKey: 'string', title: 'string?', iconName: 'string?', iconColorHex: 'string?',
        customIconUrl: 'string?', iconStyle: 'int', isArchived: 'bool', currency: 'string?',
        status: 'int', syncStatus: 'int', modifyTp: 'double', timestamp: 'double',
      }},
    ];
    const realm = new Realm({path: target, schema: defSchemas, schemaVersion: SCHEMA});
    realm.write(() => {
      realm.create('ICMutipleBookModel', {pKey: 'book-1', title: '日常', currency: 'CNY', status: 0, isArchived: false});
      realm.create('ICMutipleBookDefaultStyleModel', {
        pKey: 'style-1', title: '主账本', iconName: 'food_1', iconColorHex: '#50ABF3',
        customIconUrl: null, iconStyle: 0, isArchived: false, currency: 'CNY',
        status: 0, syncStatus: 1, modifyTp: 200, timestamp: 100,
      });
      realm.create('ICMutipleBookDefaultStyleModel', {
        pKey: 'style-2', title: '状态一主账本', iconName: 'food_1', iconColorHex: '#50ABF3',
        customIconUrl: null, iconStyle: 0, isArchived: false, currency: 'CNY',
        status: 1, syncStatus: 1, modifyTp: 300, timestamp: 200,
      });
      realm.create('ICMutipleBookDefaultStyleModel', {
        pKey: 'style-deleted', title: '已删主账本', iconName: 'food_1', iconColorHex: '#50ABF3',
        customIconUrl: null, iconStyle: 0, isArchived: false, currency: 'CNY',
        status: 2, syncStatus: 1, modifyTp: 400, timestamp: 300,
      });
      for (const cat of [
        {pKey: '0food', title: '餐饮', bookId: '', status: 1},
        {pKey: 'def-null', title: '咖啡', bookId: null, status: 0},
        {pKey: 'def-del', title: '已删', bookId: '', status: 1, isDeleted: true},
        {pKey: 'def-arch', title: '已归档', bookId: null, status: 0, isArchived: true},
        {pKey: 'b1-cat', title: '日用', bookId: 'book-1', status: 0},
      ]) {
        realm.create('ICRecordTypeModelV2', {
          type: 0, level: 0, isDeleted: false, isArchived: false, releatedTypePkey: null,
          imageName: 'food_1', index: 0, iconColorHex: null, iconStyle: 0, isDefault: 0,
          customIconUrl: null, timestamp: 0, modifyTp: 0, syncStatus: 1, ...cat,
        });
      }
      realm.create('ICRecordModel', record('def-r-null', {mutipleBookPkey: null, typePkey: '0food', status: 1, timestamp: start + 1000}));
      realm.create('ICRecordModel', record('def-r-empty', {mutipleBookPkey: '', typePkey: 'def-null', status: 0, timestamp: start + 2000}));
      realm.create('ICRecordModel', record('def-r-del', {mutipleBookPkey: null, status: 2, timestamp: start + 3000}));
      realm.create('ICRecordModel', record('b1-r1', {mutipleBookPkey: 'book-1', typePkey: 'b1-cat', status: 0, timestamp: start + 4000}));
    });
    realm.close();
    fs.chmodSync(target, 0o600);

    const books = read({action: 'books'}, target).data.items;
    assert.deepEqual(books.map(b => b.id), ['default', 'book-1']);
    assert.equal(books[0].title, '状态一主账本');
    assert.equal(books[0].name, 'default');
    assert.equal(books[0].isBuiltinDefault, true);
    assert.equal(books[0].styleId, 'style-2');

    const cats = read({action: 'categories', bookId: 'default'}, target).data.items;
    assert.deepEqual(cats.map(c => c.id).sort(), ['0food', 'def-null']);

    const defRecs = read({action: 'records', bookId: 'default', limit: 20, offset: 0}, target).data;
    assert.equal(defRecs.total, 2);
    assert.deepEqual(defRecs.items.map(r => r.id), ['def-r-empty', 'def-r-null']);

    const allRecs = read({action: 'records', allBooks: true, limit: 20, offset: 0}, target).data;
    assert.equal(allRecs.total, 3);
    assert.deepEqual(allRecs.items.map(r => r.id), ['b1-r1', 'def-r-empty', 'def-r-null']);

    const ctxDefault = read({action: 'context', book: '默认账本', marker: 'icost-cli:x'}, target).data;
    assert.deepEqual(ctxDefault.categories.map(c => c.id).sort(), ['0food', 'def-arch', 'def-del', 'def-null']);
    const ctxTitle = read({action: 'context', book: '状态一主账本', marker: 'icost-cli:x'}, target).data;
    assert.equal(ctxTitle.categories.length, 4);
    const ctxDeletedStyleTitle = read({action: 'context', book: '主账本', marker: 'icost-cli:x'}, target).data;
    assert.equal(ctxDeletedStyleTitle.categories.length, 0);

    assert.throws(() => validateRequest({action: 'records', allBooks: true, bookId: 'default', limit: 20, offset: 0}));
    assert.throws(() => validateRequest({action: 'records', allBooks: 'yes', limit: 20, offset: 0}));
    assert.throws(() => validateRequest({action: 'records', bookId: 'default', book: 'default', limit: 20, offset: 0}));
    assert.throws(() => validateRequest({action: 'categories', bookId: 'default', book: 'default'}));

    // Single-shot book selector on categories & records
    const catsByName = read({action: 'categories', book: '默认账本'}, target).data.items;
    assert.deepEqual(catsByName.map(c => c.id).sort(), ['0food', 'def-null']);
    const recsByName = read({action: 'records', book: '日常', limit: 20, offset: 0}, target).data;
    assert.equal(recsByName.resolvedBookId, 'book-1');
    assert.deepEqual(recsByName.items.map(r => r.id), ['b1-r1']);
    const missingBook = spawnSync(process.execPath, [path.join(__dirname, '..', 'src', 'realm-reader.cjs'), target],
      {input: JSON.stringify({action: 'records', book: 'no-such-book', limit: 20, offset: 0}), encoding: 'utf8', timeout: 15000});
    assert.equal(missingBook.status, 1);
    assert.equal(JSON.parse(missingBook.stderr).code, 'NOT_FOUND');
  } finally {
    fs.rmSync(other, {recursive: true, force: true});
  }
});

test('writeContext single-shot accountSelector and tagSelector resolve cleanly', () => {
  const ctx = read({action: 'writeContext', accountSelector: 'account-1', tagSelector: 'tag-zero'}).data;
  assert.equal(ctx.account.id, 'account-1');
  assert.equal(ctx.tag.id, 'tag-active-0');
  const miss = read({action: 'writeContext', accountSelector: 'no-such-acct'}).data;
  assert.equal(miss.account, null);
});
