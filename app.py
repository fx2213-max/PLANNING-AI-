"""
app.py · THE APP ENGINE (you don't need to edit this file)

Turns a plain-English question into SQL, runs it on your MotherDuck tables,
and shows the answer, a chart or map when the rows suit one, and the SQL and rows behind it.

    question ──► Gemini writes SQL ──► guardrails check it ──► MotherDuck runs it
                 (reads your data dictionary)                       │
    answer ◄── Gemini explains the rows ◄───────────────────────────┘

You change the app through app.toml and docs/data_dictionary.md.
Run it in your Codespace with:   streamlit run app.py
"""
import json
import os
import re
import tomllib

import altair as alt
import duckdb
import pandas as pd
import pydeck as pdk
import requests
import streamlit as st

DATABASE = "course"   # where pipeline.py publishes: course.main.<table>


# -----------------------------------------------------------------------------
# Settings and secrets
# -----------------------------------------------------------------------------
def read_toml(path):
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        st.error(f"There's a typo in {path}: {e}. Check quotes and brackets on that line.")
        st.stop()


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return ""
    return re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()   # drop template notes


def secret(name):
    """Streamlit Cloud: the Secrets box. Codespace: a Codespaces secret."""
    try:
        if name in st.secrets:
            return str(st.secrets[name]).strip()
    except Exception:
        pass
    return os.environ.get(name, "").strip()


settings = read_toml("app.toml")
project = read_toml("project.toml")
TABLES = [t["name"] for t in project.get("tables", [])]
DICTIONARY = read_text("docs/data_dictionary.md")
MODELS = settings.get("models", ["gemini-3.5-flash-lite", "gemini-3.8-flash"])
MAX_ROWS = int(settings.get("max_rows", 200))
MAP_MAX_ROWS = int(settings.get("map_max_rows", 2000))   # maps can show more points


# -----------------------------------------------------------------------------
# MotherDuck: the same tables your pipeline publishes every morning
# -----------------------------------------------------------------------------
@st.cache_resource
def database():
    token = secret("MOTHERDUCK_TOKEN")
    os.environ["motherduck_token"] = token
    return duckdb.connect(f"md:{DATABASE}")


@st.cache_data(ttl=600)
def describe_tables():
    """Column names and types, read live from MotherDuck."""
    out = {}
    for t in TABLES:
        try:
            cols = database().sql(f"DESCRIBE {DATABASE}.main.{t}").fetchall()
            out[t] = [(c[0], c[1]) for c in cols]
        except Exception:
            out[t] = None          # in project.toml but not on MotherDuck yet
    return out


@st.cache_data(ttl=600)
def last_refresh():
    try:
        return database().sql(
            f"SELECT strftime(last_success, '%b %-d, %Y at %-I:%M %p UTC') "
            f"FROM {DATABASE}.main.pipeline_runs").fetchone()[0]
    except Exception:
        return None


# -----------------------------------------------------------------------------
# Gemini: one request in, one answer out
# -----------------------------------------------------------------------------
class AIError(Exception):
    pass


def ask_gemini(prompt, want_json=False):
    key = secret("GEMINI_API_KEY")
    config = {"temperature": 0}
    if want_json:
        config["responseMimeType"] = "application/json"
    last = None
    for model in MODELS:                       # try each model in app.toml, in order
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": config},
            timeout=60)
        if r.status_code == 200:
            try:
                st.session_state["model_used"] = model
                return r.json()["candidates"][0]["content"]["parts"][0]["text"]
            except (KeyError, IndexError):
                raise AIError("The AI sent back an empty answer. Try rewording the question.")
        if r.status_code == 429:
            raise AIError("The free AI tier is busy: too many questions this minute (or today). "
                          "Wait a minute and ask again.")
        if r.status_code in (400, 401, 403) and "API key" in r.text:
            raise AIError("Gemini didn't accept the key. Check GEMINI_API_KEY in your secrets.")
        last = f"{model}: HTTP {r.status_code}"
        if r.status_code not in (404, 400, 503):   # 404 = that model isn't available: try the next
            break
    raise AIError(f"No AI model answered ({last}). Check the models list in app.toml.")


def schema_text():
    lines = []
    for t, cols in describe_tables().items():
        if cols:
            lines.append(f"{DATABASE}.main.{t}(" + ", ".join(f"{c} {ty}" for c, ty in cols) + ")")
    return "\n".join(lines)


def write_sql(question, error=None):
    prompt = f"""You write DuckDB SQL for a read-only question-answering app.

TABLES (the only tables you may use; always write the full name):
{schema_text()}

DATA DICTIONARY (what the tables and columns mean):
{DICTIONARY or "(none provided)"}

RULES:
- One SELECT statement only (WITH is fine). Never change data.
- Return at most {MAX_ROWS} rows; add ORDER BY so the most useful rows come first.
- Prefer a summary or analysis table when it already holds the answer.
- Choose the best visual for the answer in "chart": "bar" to compare categories, "line" for
  change over time, "map" for WHERE things are, or "none" for a single number or a plain list.
- Use "map" only if a table has latitude and longitude columns. Then SELECT them as
  latitude and longitude, plus a label column (and a number if useful), up to {MAP_MAX_ROWS} rows.
- If these tables can't answer the question, don't guess: set "answerable" to false
  and say in "reason" what data would be needed.
{settings.get("extra_instructions", "").strip()}

QUESTION: {question}
"""
    if error:
        prompt += f"\nYour previous SQL failed with this error. Fix it:\n{error}\n"
    prompt += ('\nReply with JSON only: {"answerable": true or false, "sql": "...", "reason": "...", '
               '"chart": "bar" or "line" or "map" or "none"}')
    text = ask_gemini(prompt, want_json=True)
    try:
        return json.loads(text.strip().removeprefix("```json").removesuffix("```"))
    except json.JSONDecodeError:
        raise AIError("The AI's reply wasn't in the expected format. Try asking again.")


def explain(question, sql, df):
    rows = df.head(50).to_csv(index=False) if len(df) else "(no rows)"
    prompt = f"""Answer the question in 1 to 3 plain-English sentences for a non-technical reader,
using ONLY the rows below. Include the key numbers. If there are no rows, say no matching data
was found. Don't mention SQL.

QUESTION: {question}
ROWS ({len(df)} total, first 50 shown):
{rows}"""
    return ask_gemini(prompt).strip()


# -----------------------------------------------------------------------------
# Guardrails: the AI's SQL is checked before it touches your data
# -----------------------------------------------------------------------------
BLOCKED = r"\b(insert|update|delete|drop|create|alter|attach|detach|copy|export|import|install|" \
          r"load|pragma|set|call|truncate|grant|checkpoint|vacuum)\b"
BLOCKED_FUNCTIONS = r"\b(read_\w+|glob|query_table|sniff_csv|getenv)\s*\("


def guard(sql, limit=None):
    """Returns (safe_sql, None) or (None, the reason it was blocked)."""
    s = (sql or "").strip().rstrip(";").strip()
    no_strings = re.sub(r"'[^']*'", "''", s)           # ignore words inside 'text values'
    if not s:
        return None, "The AI didn't write any SQL."
    if ";" in no_strings:
        return None, "Blocked: more than one statement."
    if not re.match(r"(?is)^\s*(select|with)\b", s):
        return None, "Blocked: only SELECT questions are allowed."
    if re.search(BLOCKED, no_strings, re.I):
        return None, "Blocked: the SQL tried to change or load data."
    if re.search(BLOCKED_FUNCTIONS, no_strings, re.I):
        return None, "Blocked: the SQL tried to read files or settings."
    return f"SELECT * FROM (\n{s}\n) AS answer LIMIT {limit or MAX_ROWS}", None


def run(sql):
    con = database().cursor()
    con.execute("BEGIN TRANSACTION")       # a second safety net: nothing is ever saved
    try:
        return con.sql(sql).df()
    finally:
        con.execute("ROLLBACK")


def answer(question):
    plan = write_sql(question)
    if not plan.get("answerable", True) or not plan.get("sql"):
        return {"question": question, "status": "cannot",
                "text": plan.get("reason") or "This data can't answer that question."}
    for attempt in (1, 2):                 # if the SQL fails, the AI gets one try to fix it
        limit = MAP_MAX_ROWS if plan.get("chart") == "map" else MAX_ROWS
        safe, blocked = guard(plan.get("sql"), limit)
        if blocked:
            return {"question": question, "status": "blocked", "text": blocked, "sql": plan.get("sql")}
        try:
            df = run(safe)
            break
        except duckdb.Error as e:
            if attempt == 2:
                return {"question": question, "status": "error", "sql": plan.get("sql"),
                        "text": f"The SQL didn't run: {str(e).splitlines()[0]}"}
            plan = write_sql(question, error=f"{plan.get('sql')}\n{e}")
    return {"question": question, "status": "ok", "sql": plan["sql"], "rows": df,
            "text": explain(question, plan["sql"], df), "fixed": attempt == 2,
            "chart": plan.get("chart")}



# -----------------------------------------------------------------------------
# Charts: drawn from the same rows, so they stay traceable to the SQL
# -----------------------------------------------------------------------------
def chart_for(df, prefer=None):
    """A line chart for dates, a bar chart for categories, or None."""
    if df is None or len(df) < 2:
        return None
    df = df.copy()
    nums = [c for c in df.columns if pd.api.types.is_numeric_dtype(df[c]) and not pd.api.types.is_bool_dtype(df[c])]
    dates = []
    for c in df.columns:
        if c in nums:
            continue
        if pd.api.types.is_datetime64_any_dtype(df[c]):
            dates.append(c)
        elif df[c].dtype == object and len(df[c].dropna()) and all(hasattr(v, "year") and hasattr(v, "month") for v in df[c].dropna().head(20)):
            df[c] = pd.to_datetime(df[c]); dates.append(c)
    cats = [c for c in df.columns if c not in nums and c not in dates]
    if not nums:
        return None
    y = nums[0]
    if dates and prefer != "bar":
        x = dates[0]
        enc = dict(x=alt.X(x, title=x), y=alt.Y(y, title=y), tooltip=list(df.columns))
        series = [c for c in cats if 1 < df[c].nunique() <= 8]
        if series:
            enc["color"] = alt.Color(series[0], title=series[0])
        return alt.Chart(df).mark_line(point=True).encode(**enc).properties(width="container", height=280)
    if (cats or dates) and len(df) <= 30 and prefer != "line":
        x = (cats or dates)[0]
        return (alt.Chart(df).mark_bar().encode(
                    x=alt.X(x, sort=None, title=x), y=alt.Y(y, title=y), tooltip=list(df.columns))
                .properties(width="container", height=280))
    return None


LAT_NAMES = {"latitude", "lat"}
LON_NAMES = {"longitude", "lon", "lng", "long"}


def coords(df):
    """The latitude and longitude columns, if the rows have them."""
    if df is None or not len(df):
        return None, None
    lat = next((c for c in df.columns if str(c).lower() in LAT_NAMES), None)
    lon = next((c for c in df.columns if str(c).lower() in LON_NAMES), None)
    return lat, lon


def map_for(df):
    """Dots on a map, sized by the first number column if there is one."""
    lat, lon = coords(df)
    if not lat or not lon:
        return None
    pts = df.copy()
    pts[lat] = pd.to_numeric(pts[lat], errors="coerce")
    pts[lon] = pd.to_numeric(pts[lon], errors="coerce")
    pts = pts[pts[lat].between(-90, 90) & pts[lon].between(-180, 180)].dropna(subset=[lat, lon])
    pts = pts[(pts[lat] != 0) | (pts[lon] != 0)]
    if pts.empty:
        return None
    nums = [c for c in pts.columns if c not in (lat, lon) and pd.api.types.is_numeric_dtype(pts[c])]
    if nums and pts[nums[0]].max() > 0:
        pts["_r"] = 60 + 600 * (pts[nums[0]] / pts[nums[0]].max())
    else:
        pts["_r"] = 60
    for c in pts.columns:                       # pydeck can't send dates or decimals as-is
        if not pd.api.types.is_numeric_dtype(pts[c]):
            pts[c] = pts[c].astype(str)
    label = [c for c in pts.columns if c not in (lat, lon, "_r")][:4]
    tip = "<br/>".join(f"<b>{c}</b>: {{{c}}}" for c in label) or f"{{{lat}}}, {{{lon}}}"
    layer = pdk.Layer("ScatterplotLayer", data=pts, get_position=[lon, lat], get_radius="_r",
                      get_fill_color=[194, 84, 58, 150], pickable=True, radius_min_pixels=3)
    view = pdk.ViewState(latitude=float(pts[lat].median()), longitude=float(pts[lon].median()), zoom=10)
    return pdk.Deck(layers=[layer], initial_view_state=view, tooltip={"html": tip}, map_style=None), len(pts)


def show_visual(item):
    """Map, chart, or nothing, based on the AI's suggestion and the shape of the rows."""
    df, kind = item.get("rows"), item.get("chart")
    if df is None or kind == "none":
        return
    lat, lon = coords(df)
    if lat and lon and kind in ("map", None):
        made = map_for(df)
        if made:
            deck, n = made
            st.pydeck_chart(deck)
            st.caption(f"Map of {n} rows below, not drawn by the AI. Hover over a dot for details.")
            return
    pic = chart_for(df.drop(columns=[c for c in (lat, lon) if c]), prefer=kind)
    if pic is not None:
        st.altair_chart(pic)
        st.caption("Chart drawn from the rows below, not by the AI.")

# -----------------------------------------------------------------------------
# The page
# -----------------------------------------------------------------------------
st.set_page_config(page_title=settings.get("title", "Ask the data"), page_icon="💬", layout="centered")
st.title(settings.get("title", "Ask the data"))
if settings.get("description"):
    st.write(settings["description"])

missing = [n for n in ("MOTHERDUCK_TOKEN", "GEMINI_API_KEY") if not secret(n)]
if missing:
    st.error("Missing secret: " + ", ".join(missing) + ". On Streamlit Cloud: share.streamlit.io → "
             "your app's ⋮ → Settings → Secrets. In a Codespace: add it as a Codespaces secret, then restart.")
    st.stop()
if not TABLES:
    st.error("No tables found. app.py reads the [[tables]] list in project.toml.")
    st.stop()

try:
    found = describe_tables()
except Exception as e:
    st.error(f"Couldn't reach MotherDuck: {e}. Check MOTHERDUCK_TOKEN.")
    st.stop()
if not any(found.values()):
    st.error("None of your tables are on MotherDuck yet. Run your pipeline (GitHub Actions → "
             "Run workflow) and reload this page.")
    st.stop()

refreshed = last_refresh()
st.caption(f"Data refreshed {refreshed} by a daily pipeline." if refreshed else
           "Refresh time unknown: has your pipeline published yet?")

with st.sidebar:
    st.header("About this data")
    st.write("Answers come only from these tables:")
    for t, cols in found.items():
        st.write(f"- `{t}`" + ("" if cols else " (not on MotherDuck yet)"))
    st.write("Every answer shows the SQL and rows behind it, so you can check it.")
    if DICTIONARY:
        with st.expander("Data dictionary"):
            st.markdown(DICTIONARY)
    st.caption(f"AI model: {st.session_state.get('model_used', MODELS[0])}. Free tier: questions "
               "and table descriptions are sent to Google. Public data only.")

if "history" not in st.session_state:
    st.session_state.history = []

st.write("**Try one:**")
cols = st.columns(2)
clicked = None
for i, q in enumerate(settings.get("examples", [])[:6]):
    if cols[i % 2].button(q, key=f"example{i}"):
        clicked = q

question = st.chat_input("Ask a question about this data") or clicked
if question:
    with st.spinner("Writing SQL, running it, reading the rows…"):
        try:
            st.session_state.history.insert(0, answer(question))
        except AIError as e:
            st.session_state.history.insert(0, {"question": question, "status": "ai", "text": str(e)})

for item in st.session_state.history:
    st.divider()
    st.subheader(item["question"])
    if item["status"] == "ok":
        st.success(item["text"])
        show_visual(item)
    elif item["status"] == "cannot":
        st.warning("This data can't answer that. " + item["text"])
    else:
        st.error(item["text"])
    if item.get("sql"):
        with st.expander("How this answer was made", expanded=item is st.session_state.history[0]):
            st.write("**1. The SQL the AI wrote**" + (" (it fixed its first try)" if item.get("fixed") else ""))
            st.code(item["sql"], language="sql")
            if "rows" in item:
                st.write(f"**2. The rows it returned** ({len(item['rows'])})")
                st.dataframe(item["rows"], hide_index=True)
