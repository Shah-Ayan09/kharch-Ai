// node tests/stage1.mjs [path to PGlite dist/index.js] from the project root
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'
const { PGlite } = await import(process.argv[2] ? pathToFileURL(process.argv[2]).href : '@electric-sql/pglite')
let db = new PGlite()
const source = readFileSync('financemain.py', 'utf8')
const migration = readFileSync('migrations/001_direction_bucket.sql', 'utf8')
// Extract actual SQL without importing the app or reading DATABASE_URL.
function queries(name) {
  const body = source.split('def ' + name + '(')[1].split('\ndef ')[0]
  return [...body.matchAll(/cur\.execute\(("""|'''|")([\s\S]*?)\1/g)].map(m => {
    let i = 0
    return m[2].replaceAll('%s', () => '$' + ++i)
  })
}
const fresh = queries('initialize_database').slice(0,3).join(';')
const pools = readFileSync('migrations/002_pools.sql', 'utf8') + readFileSync('migrations/003_expense_details.sql', 'utf8')
const legacy = queries('initialize_database').slice(0,2).join(';').replace(/,\s+direction TEXT[\s\S]*?after_snapshot BOOLEAN NOT NULL DEFAULT FALSE,\s+description TEXT(?:,\s+original_created_at TIMESTAMP)?/g, '')
const tables = ['transactions', 'deleted_transactions']
const rows = async sql => (await db.query(sql)).rows
const schema = async () => [
  await rows("SELECT table_name,column_name,data_type,is_nullable,column_default FROM information_schema.columns WHERE table_schema='public' ORDER BY 1,2"),
  await rows("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace='public'::regnamespace ORDER BY 1")
]
const snapshot = async table => rows("SELECT id, category, encode(float4send(amount),'hex') AS bits FROM " + table + " ORDER BY id")
await db.exec(legacy)
const before = {}
for (const t of tables) {
  await db.exec("INSERT INTO " + t + " (date,time,amount,category) VALUES ('d','t',12.34567,'Food'),('d','t',0.1,NULL)")
  before[t] = await snapshot(t)
}
await db.exec(migration)
for (const t of tables) {
  assert.deepEqual(await snapshot(t), before[t])
  assert.deepEqual(await rows("SELECT DISTINCT direction,bucket FROM " + t), [{direction:'debit',bucket:'personal'}])
  await db.exec("INSERT INTO " + t + " (date,time,amount,direction,bucket) VALUES ('d','t',1,'credit',NULL),('d','t',2,'debit','household')")
}
const all = () => Promise.all(tables.map(t => rows('SELECT * FROM '+t+' ORDER BY id')))
const once = await all()
const stage1 = await schema()
await db.exec(migration)
assert.deepEqual(await all(), once)
assert.deepEqual(await schema(), stage1)
await db.exec(pools)
const migrated = await schema()
await db.exec(pools)
assert.deepEqual(await schema(), migrated)
for (const t of tables) {
  assert.deepEqual((await snapshot(t)).slice(0,2), before[t])
  assert.deepEqual((await rows('SELECT direction,bucket FROM '+t+' ORDER BY id')),
                   once[tables.indexOf(t)].map(({direction,bucket}) => ({direction,bucket})))
}
console.log('PASS legacy defaults, category and REAL bytes, repeat migration')
async function checkTables() {
  for (const t of tables) {
    const insert = 'INSERT INTO '+t+' (date,time,amount,direction,bucket) VALUES (\'d\',\'t\',1,$1,$2)'
    for (const pair of [['bad','personal'],[null,'personal'],['credit','bad']])
      await assert.rejects(db.query(insert,pair), {code:pair[0]===null?'23502':'23514'})
  }
}
await checkTables()
async function move(name,id) {
  const [select,insert,remove] = queries(name)
  await db.exec('BEGIN')
  const {rows:[row]} = await db.query(select,[id])
  const result = await db.query(insert+' RETURNING id',Object.values(row))
  assert.equal((await db.query(remove,[id])).affectedRows,1)
  await db.exec('COMMIT')
  return result.rows[0].id
}
for (const direction of ['debit','credit']) {
  for (const bucket of ['personal','household',null]) {
    const {rows:[{id}]} = await db.query("INSERT INTO transactions (date,time,amount,category,direction,bucket) VALUES ('d','t',23.4567,'Food',$1,$2) RETURNING id",[direction,bucket])
    const get = async (t,k) => rows("SELECT date,time,encode(float4send(amount),'hex'),category,direction,bucket FROM "+t+" WHERE id="+k)
    const original = await get(tables[0],id)
    const trash = await move('delete_transaction',id)
    assert.deepEqual(await get(tables[1],trash),original)
    const restored = await move('restore_transaction',trash)
    assert.equal(restored,id)
    assert.deepEqual(await get(tables[0],restored),original)
  }
}
console.log('PASS six trash/restore SQL round trips')
await db.close()

db = new PGlite()
await db.exec(fresh)
assert.deepEqual(await schema(), migrated)
await checkTables()
await db.exec(migration)
await db.exec(pools)
assert.deepEqual(await schema(), migrated)
console.log('PASS fresh schema parity, constraints on both paths, migration on fresh')
await db.close()
