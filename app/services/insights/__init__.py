"""Insights: news / scam / market feeds (daily + "Update now"), market data with Monte Carlo simulations and AI
suggestions, visualizations with stored AI Q&A, spreadsheet analysis, chart detection in images, trip / day / study /
business planners and the cost estimator (machine drawings + receipts).

Modules
    common          time/text helpers, disclaimers, progress ``Reporter``, strict LLM JSON helper
    net             the single outbound-HTTP seam (safe_http) + web search (registry tool or DuckDuckGo HTML)
    feeds           RSS/Atom feeds -> NewsItem (dedupe by URL, embeddings, live sync)
    knowledge_bridge  scam techniques from trusted feeds -> KnowledgeItem (dedupe by title similarity)
    scheduler       daily update at DAILY_UPDATE_HOUR (local time) + catch-up + status
    market          watchlist, Stooq CSV / Yahoo / CoinGecko history, MarketQuote cache, AI suggestions
    montecarlo      GBM simulation (numpy), percentile fan, probability of loss, VaR / CVaR
    viz             Visualization CRUD, chart-spec validation, data summary for AI questions
    files_io        workspace file access (chat grants), uploads (ClamAV), images / PDF pages
    ocr             RapidOCR wrapper
    excel           spreadsheet profiling -> charts + AI summary
    chart_image     chart detection + extraction from images -> Visualization
    trips           trip / day / study / business plans
    costs           cost estimates from drawings, receipts -> spreadsheet
    scam            scam.check(text): rules + knowledge base + LLM verdict
    jobs            queue job handlers used by the pages and the scheduler
"""
