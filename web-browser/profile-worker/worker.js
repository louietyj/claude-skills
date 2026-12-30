// The store behind pinchtab-profile: one Durable Object per browser profile. It
// holds the profile's latest cookies and localStorage, and decides which
// sandbox may use it. Everything arrives encrypted by the keeper
// (../profile-keeper.mjs), part names included; this never sees a cookie.
//
// Each claim gets the next generation number, and writes from an older one are
// refused, so a sandbox that wakes up after losing the profile can't overwrite it.
//
// All routes want Authorization: Bearer PROFILE_TOKEN.
//   POST   /p/:name/claim   {ticket, who} -> {gen, parts} | 409 {busy, position, ...}
//                           Poll it to wait in line. The holder's own ticket is
//                           granted again at once, as a new generation.
//   POST   /p/:name/save    {gen, seq, put?, del?, active_ms?, release?, proxy?} -> {ok, waiting}
//                           Also the heartbeat, with nothing to put. seq must rise
//                           with every attempt, retries included. proxy, the
//                           profile's usual way out, is kept in the clear.
//                           409 {lost: true} once someone else holds the profile.
//   POST   /p/:name/about   {about}: one line on whose account it is, in the clear
//   GET    /p               every profile, as below, with its name
//   GET    /p/:name         who holds it, about, its proxy and how big it is; never its contents
//   DELETE /p/:name         forget the saved state; refused while it is held
//   GET    /health

const LEASE_MS = 5 * 60_000;   // silence after which a holder is given up on
const WAITER_MS = 45_000;      // a waiter that stops polling loses its place
const CHUNK = 1_000_000;       // SQLite rows are capped at 2 MB
const ABOUT_MAX = 160;
const NAME_RE = /^[a-z0-9][a-z0-9-]{0,39}$/;
const INDEX = "_index";        // one more object, which NAME_RE can't match: the names in use

const json = (o, c = 200) =>
  new Response(JSON.stringify(o), { status: c, headers: { "content-type": "application/json" } });

export class Profile {
  constructor(ctx, env) {
    this.sql = ctx.storage.sql;
    this.leaseMs = Number(env.LEASE_MS) || LEASE_MS;
    this.sql.exec("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)");
    this.sql.exec("CREATE TABLE IF NOT EXISTS parts (id TEXT, n INTEGER, data TEXT, PRIMARY KEY (id, n))");
  }

  get(k, otherwise) {
    const row = this.sql.exec("SELECT v FROM meta WHERE k = ?", k).toArray()[0];
    return row ? JSON.parse(row.v) : otherwise;
  }

  set(k, v) {
    this.sql.exec("INSERT OR REPLACE INTO meta VALUES (?, ?)", k, JSON.stringify(v));
  }

  parts() {
    const out = {};
    for (const { id, data } of this.sql.exec("SELECT id, data FROM parts ORDER BY id, n")) {
      out[id] = (out[id] ?? "") + data;
    }
    return out;
  }

  // No awaits past this point: each request's writes commit together or not at all.
  async fetch(req) {
    const body = req.method === "POST" ? await req.json().catch(() => ({})) : {};
    const action = new URL(req.url).pathname.slice(1);
    const now = Date.now();
    const lease = this.get("lease", { gen: 0, held: false });
    const live = lease.held && now - lease.last < this.leaseMs;
    const waiters = this.get("waiters", []).filter((w) => now - w.last < WAITER_MS);
    const holder = () => ({ who: lease.who, since: lease.since, last: lease.last, active: lease.active });

    if (action === "names") {   // the index object only
      const names = this.get("names", []);
      if (body.add && !names.includes(body.add)) this.set("names", [...names, body.add].sort());
      return json(names);
    }

    if (action === "claim") {
      const ticket = String(body.ticket ?? "");
      if (!ticket) return json({ error: "missing ticket" }, 400);
      if (!(live && lease.ticket === ticket)) {
        const mine = waiters.find((w) => w.ticket === ticket);
        if (mine) mine.last = now;
        else waiters.push({ ticket, last: now });
        const position = waiters.findIndex((w) => w.ticket === ticket);
        if (live || position > 0) {
          this.set("waiters", waiters);
          return json({ busy: live, position: position + 1, ...(live ? { holder: holder() } : {}) }, 409);
        }
        this.set("waiters", waiters.slice(1));
      }
      this.set("lease", { gen: lease.gen + 1, seq: 0, held: true, ticket,
        who: String(body.who ?? "").slice(0, 200), since: now, last: now, active: now });
      return json({ gen: lease.gen + 1, parts: this.parts(), abandoned: lease.held });
    }

    if (action === "save") {
      const { gen, seq, put = {}, del = [], release = false } = body;
      if (!Number.isInteger(gen) || !Number.isInteger(seq)) return json({ error: "gen and seq must be integers" }, 400);
      if (gen !== lease.gen) return json({ lost: true }, 409);
      // One overtaken by a later save, which carried everything this one did.
      if (seq <= lease.seq) return json({ ok: true, waiting: waiters.length });
      // Released already: only a release whose answer was lost comes again.
      if (!lease.held) return release ? json({ ok: true, waiting: waiters.length }) : json({ lost: true }, 409);

      for (const id of [...Object.keys(put), ...del]) this.sql.exec("DELETE FROM parts WHERE id = ?", id);
      for (const [id, data] of Object.entries(put)) {
        for (let n = 0; n * CHUNK < data.length; n++) {
          this.sql.exec("INSERT INTO parts VALUES (?, ?, ?)", id, n, data.slice(n * CHUNK, (n + 1) * CHUNK));
        }
      }
      if (Object.keys(put).length || del.length) this.set("saved", now);
      if (["home", "none"].includes(body.proxy)) this.set("proxy", body.proxy);
      this.set("lease", { ...lease, seq, last: now, active: now - (Number(body.active_ms) || 0), held: !release });
      return json({ ok: true, waiting: waiters.length });
    }

    if (action === "status") {
      const { n, size } = this.sql.exec("SELECT COUNT(DISTINCT id) n, COALESCE(SUM(LENGTH(data)), 0) size FROM parts").one();
      return json({ held: live, gen: lease.gen, saved: this.get("saved", null), parts: n, size,
        about: this.get("about", null), proxy: this.get("proxy", null),
        waiting: waiters.length, ...(live ? { holder: holder() } : {}) });
    }

    if (action === "about") {
      const about = String(body.about ?? "").replace(/\s+/g, " ").trim();
      if (!about || about.length > ABOUT_MAX) return json({ error: `about must be 1-${ABOUT_MAX} characters` }, 400);
      if (!live && !this.get("saved", null)) return json({ error: "no such profile" }, 404);
      this.set("about", about);
      return json({ ok: true });
    }

    if (action === "forget") {
      if (live) return json({ error: "in use", holder: holder() }, 409);
      this.sql.exec("DELETE FROM parts");
      this.set("saved", null);
      this.set("about", null);
      // The generation moves on, so a holder that went quiet can't write its state back.
      this.set("lease", { gen: lease.gen + 1, held: false });
      return json({ ok: true });
    }
    return json({ error: "not found" }, 404);
  }
}

export default {
  async fetch(req, env) {
    const path = new URL(req.url).pathname;
    if (path === "/health") return json({ ok: true, token: !!env.PROFILE_TOKEN });

    // An unset secret closes the gate rather than opening it.
    const token = (req.headers.get("authorization") ?? "").replace(/^Bearer\s+/i, "");
    if (!env.PROFILE_TOKEN || token !== env.PROFILE_TOKEN) return json({ error: "unauthorized" }, 401);

    const object = (name) => env.PROFILE.get(env.PROFILE.idFromName(name));
    const names = async (add) => (await object(INDEX).fetch("https://profile/names",
      { method: "POST", body: JSON.stringify({ add }) })).json();
    if (req.method === "GET" && path === "/p") {
      const all = await Promise.all((await names()).map(async (name) =>
        ({ name, ...(await (await object(name).fetch("https://profile/status")).json()) })));
      // A claim lists a name before anything is saved under it, and a forgotten one stays listed.
      return json({ profiles: all.filter((s) => s.saved) });
    }

    const [, p, name, verb, extra] = path.split("/");
    if (p !== "p" || !NAME_RE.test(name ?? "") || extra !== undefined) return json({ error: "not found" }, 404);
    const action = { "POST claim": "claim", "POST save": "save", "POST about": "about", "GET ": "status", "DELETE ": "forget" }[
      `${req.method} ${verb ?? ""}`];
    if (!action) return json({ error: "not found" }, 404);
    const res = await object(name).fetch(`https://profile/${action}`, { method: req.method, body: req.body });
    // The list is a convenience: failing to add to it must not cost anyone the claim.
    if (action === "claim" && res.ok) await names(name).catch(() => {});
    return res;
  },
};
