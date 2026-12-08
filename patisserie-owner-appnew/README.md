# Crumb & Cream — Patisserie Owner Studio

A mobile-framed web application for cake shop owners to manage their bakery catalog, log daily sales, track real-time profit/loss, view smart bake recommendations, and inspect Daily/Weekly/Monthly & peak-hour analytics.

## Quick Start (SQLite Persistent Database)

1. Install dependencies (Flask 3+):
   ```bash
   pip install -r requirements.txt
   ```
2. Run the app:
   ```bash
   python app.py
   ```
3. Open `http://127.0.0.1:5050` in your browser.

On first load, `data/patisserie.db` is created with empty `cakes`, `sales`, and `shop_settings` tables. The app starts from zero: you add your own items and sales, and everything you save stays stored permanently (there is no reset or auto-seeding). Uploaded cake photos are persisted in `storage/cakes/`.

## Using Supabase (Postgres + Storage)

1. Run `supabase/schema.sql` inside your Supabase project's **SQL Editor** to create the `cakes`, `sales`, and `shop_settings` tables plus the `cakes-images` storage bucket.
2. Update `.env`:
   ```env
   DB_PROVIDER=supabase
   SUPABASE_URL=https://your-project.supabase.co
   SUPABASE_SERVICE_ROLE_KEY=your-service-role-key
   SUPABASE_STORAGE_BUCKET=cakes-images
   ```
3. Restart `python app.py`.

## Deploy to Netlify (via GitHub)

1. Push this folder to a GitHub repository.
2. In Netlify choose **Add new site → Import from Git** and select the repo. The settings are read from `netlify.toml` (publish directory `public`, functions in `netlify/functions`).
3. Deploy. The Netlify Function (`netlify/functions/api.mjs`) stores data in Netlify Blobs by default, or in Supabase if you add `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` (and optionally `SUPABASE_STORAGE_BUCKET`) under **Site settings → Environment variables**.
4. Optional: set `APP_TIMEZONE` (default `Asia/Kolkata`) so "today" and peak hours follow your shop's clock.

`public/` is a copy of `templates/index.html` + `static/` (rebuilt automatically on every Netlify build). If you only drag-and-drop the `public` folder onto Netlify Drop, the app runs in browser-storage demo mode (no server).
