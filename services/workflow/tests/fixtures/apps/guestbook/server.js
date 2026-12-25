const express = require('express');
const { Pool } = require('pg');

const app = express();
const pool = new Pool({ connectionString: process.env.DATABASE_URL });
app.use(express.urlencoded({ extended: false }));

const escape = (s) => s.replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[c]);
const wrap = (fn) => (req, res, next) => fn(req, res).catch(next);

app.get('/', wrap(async (req, res) => {
  const { rows } = await pool.query('SELECT author, message FROM notes ORDER BY id DESC');
  res.send(`<!doctype html><title>guestbook</title><h1>guestbook</h1>
    <form method="post" action="/notes">
      <input name="author" placeholder="your name" required>
      <textarea name="message" placeholder="say hello" required></textarea>
      <button>sign</button>
    </form>
    <ul>${rows.map((r) => `<li><b>${escape(r.author)}</b>: ${escape(r.message)}</li>`).join('')}</ul>`);
}));

app.post('/notes', wrap(async (req, res) => {
  const { author, message } = req.body;
  await pool.query(`INSERT INTO notes (author, message) VALUES ('${author}', '${message}')`);
  res.redirect('/');
}));

app.listen(3000, () => console.log('guestbook on 3000'));
