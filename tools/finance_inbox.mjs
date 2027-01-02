// 財務規劃台「更新信箱」：用平台公開的公鑰加密一筆更新，放進 docs/finance/inbox.json。
// 加密的人（例如 Claude）看不到平台資料，也不需要密碼；只有平台解鎖後才打得開、自動套用。
//
//   加一筆：node tools/finance_inbox.mjs add 更新.json [docs/finance/vault.json] [docs/finance/inbox.json] [--kind 類別 [--replace]]
//           --kind 會以明文標在這筆外面（例如 holdings）；加 --replace 會先刪掉同類別的舊筆（僅人工明確確認後使用；自動持股同步不覆蓋未核對舊筆）
//   列出：  node tools/finance_inbox.mjs list [docs/finance/inbox.json]
//   清掉：  node tools/finance_inbox.mjs prune 保留筆數 [docs/finance/inbox.json]
//
// 更新.json 格式：
//   { "summary": "115-11 月報：存款、③、持股、保單、11 月收支",
//     "ops": [
//       { "op": "upsert", "path": "assets",   "key": "name", "value": { "name": "台銀活存（兩個帳戶）", "amount": 25294, "asof": "2026-11-30" } },
//       { "op": "upsert", "path": "monthly",  "key": "month", "value": { "month": "2026-11", "income": 86083, ... } },
//       { "op": "set",    "path": "policy.value", "value": 3993962 },
//       { "op": "remove", "path": "holdings", "key": "id", "match": "3501" },
//       { "op": "push",   "path": "actions",  "value": { "done": false, "when": "2026/12", "text": "…" } },
//       { "op": "sync", "path": "holdings", "key": "id", "source": "永豐", "asof": "2026-12-01", "observedAt": "2026-12-01T07:00:00Z", "values": [ { "id": "0056", "shares": 1000, "cost": 36000, "syncAt": "2026-12-01" } ] } ] }
// upsert 只覆蓋 value 裡有的欄位，其他欄位（例如你在網頁上寫的備註）保留。
// sync：values 逐筆 upsert（標上 src:"同步"）；以前同步進來、這次沒有的，保留股數並標示待核對。來源、日期或時間未明的舊同步不自動套用。
import { readFileSync, writeFileSync, existsSync } from "node:fs";
import { webcrypto as crypto, randomBytes } from "node:crypto";

const EC = { name: "ECDH", namedCurve: "P-256" };
const b64 = (u8) => Buffer.from(u8).toString("base64");
const loadBox = (p) => (existsSync(p) ? JSON.parse(readFileSync(p, "utf8")) : { v: 1, items: [] });
const saveBox = (p, box) => writeFileSync(p, JSON.stringify(box, null, 1) + "\n");

export async function sealItem(pubJwk, update) {
  if (!update || !Array.isArray(update.ops)) throw new Error("更新內容要有 ops 陣列");
  const pub = await crypto.subtle.importKey("jwk", pubJwk, EC, false, []);
  const eph = await crypto.subtle.generateKey(EC, true, ["deriveKey"]);
  const key = await crypto.subtle.deriveKey({ name: "ECDH", public: pub }, eph.privateKey,
    { name: "AES-GCM", length: 256 }, false, ["encrypt"]);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key,
    new TextEncoder().encode(JSON.stringify(update))));
  const epk = await crypto.subtle.exportKey("jwk", eph.publicKey);
  const now = new Date().toISOString();
  return { id: now.slice(0, 10) + "-" + randomBytes(4).toString("hex"), created: now,
    epk: { kty: epk.kty, crv: epk.crv, x: epk.x, y: epk.y }, iv: b64(iv), ct: b64(ct) };
}

async function main() {
  const [, , mode, ...args] = process.argv;
  if (mode === "add") {
    const flags = {}, pos = [];
    for (let i = 0; i < args.length; i++) {
      if (args[i] === "--kind") flags.kind = args[++i];
      else if (args[i] === "--replace") flags.replace = true;
      else pos.push(args[i]);
    }
    const [src, vaultPath = "docs/finance/vault.json", boxPath = "docs/finance/inbox.json"] = pos;
    if (!src) throw new Error("用法：node tools/finance_inbox.mjs add 更新.json");
    const vault = JSON.parse(readFileSync(vaultPath, "utf8"));
    if (!vault.pub) throw new Error("vault.json 還沒有公開鎖（pub）：請先在平台解鎖一次並按「儲存」");
    const item = await sealItem(vault.pub, JSON.parse(readFileSync(src, "utf8")));
    if (flags.kind) item.kind = flags.kind;
    const box = loadBox(boxPath);
    if (flags.kind && flags.replace) box.items = box.items.filter((it) => it.kind !== flags.kind);
    box.items.push(item);
    saveBox(boxPath, box);
    console.log(`已加入 ${item.id} → ${boxPath}（共 ${box.items.length} 筆）`);
  } else if (mode === "list") {
    const box = loadBox(args[0] || "docs/finance/inbox.json");
    box.items.forEach((it) => console.log(it.id, it.created));
    console.log(`共 ${box.items.length} 筆`);
  } else if (mode === "prune") {
    const keep = Number(args[0]);
    const p = args[1] || "docs/finance/inbox.json";
    if (!(keep >= 0)) throw new Error("用法：node tools/finance_inbox.mjs prune 保留筆數");
    const box = loadBox(p);
    box.items = keep ? box.items.slice(-keep) : [];
    saveBox(p, box);
    console.log(`保留最近 ${box.items.length} 筆`);
  } else {
    console.error("用法：node tools/finance_inbox.mjs add|list|prune …");
    process.exit(1);
  }
}

if (import.meta.url === `file://${process.argv[1]}`) {
  main().catch((e) => { console.error(e.message); process.exit(1); });
}
