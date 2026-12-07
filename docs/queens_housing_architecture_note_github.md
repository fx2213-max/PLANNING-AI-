# Queens Housing Explorer — Architecture Note

**Project:** Queens Housing Explorer  
**App:** https://florasapp.streamlit.app/  
**Repo:** https://github.com/fx2213-max/PLANNING-AI-

**Who it's for:** Queens renters and tenant advocates who want to explore recently reported housing maintenance problems, especially heating and hot-water issues.

## The system

```text
[NYC HPD Socrata API: ygpa-z7cr]
             |
  GitHub Actions: daily at [HH:MM UTC]
  (pipeline.py + project.toml)
             v
[6 data checks] ---- fail ---> Stop; nothing published
             | pass
             v
[MotherDuck: 4 tables]
  housing_complaints (individual problem records)
  housing_daily_trend (daily counts)
  housing_building_summary (building summaries)
  housing_top_buildings (top 20)
             |
             v
[Streamlit app] <----> [Gemini writes SQL using
  SQL + results,         docs/data_dictionary.md]
  charts + maps
             |
             v
"Where are heating and hot-water problems in Queens?"
```

## Three decisions and their trade-offs

| Decision | What I chose | What I didn't choose | What I gained / gave up |
|---|---|---|---|
| **1. Data collection** | Query the past 14 days, newest first, with a **5,000-row cap**. | Download all available records every time. | Faster, more manageable runs, but the cap cuts off older records. The Dec. 6 snapshot spans from Nov. 25 to Dec. 5 (11 days); Nov. 25 may be incomplete. |
| **2. Data checks** | Check nonempty input, building IDs, unique problem IDs, latitude, Queens-only values, and recency before publishing. | Publish raw records without checks. | Catches common errors, but cannot confirm that reports are accurate or equally representative of all neighborhoods. |
| **3. AI interface** | Use Gemini to write SQL, and show the SQL, rows, and charts/maps. | Use only preset dashboard questions. | More flexible exploration, but AI can misunderstand questions; query guards are not a complete security solution. |

## What it handles well, and what it can't do

**Handles well:** Comparing recent problem types and showing locations. 

**Known limits:** The 5,000-row cap leaves out some dates; reported **problem records** are not confirmed violations or building-quality ratings; AI-generated queries and map row limits can affect results.

## What leaves my control

Gemini receives each question, table schema, and data dictionary. It also sees up to 50 returned rows when explaining an answer. This is reasonable for public NYC Open Data. With private tenant data, I would remove identifiers, limit shared fields, and add stricter access controls.

## AI use

I used ChatGPT to troubleshoot the pipeline, check app behavior, coding and improve this write-up. Gemini powers the app's SQL generation and explanations. I checked the key figures against GitHub Actions logs and MotherDuck.
