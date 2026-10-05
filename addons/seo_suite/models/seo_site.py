# -*- coding: utf-8 -*-
"""Multi-page site crawl — discovers URLs (sitemap + internal links) and
audits every page, then reports cross-page issues."""
import json
import logging
import re
import threading
import time
from collections import Counter
from datetime import timedelta
from urllib.parse import urlsplit

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..crawler import analyze_site, crawl, progress_message

_logger = logging.getLogger(__name__)


def _defect_label(message):
    """The defect behind an issue message, without its per-page detail.

    Grouping on the raw message split one rule into several defects:
    "Thin content (163 words)" and "Thin content (163 words, 3% text)"
    are the same thing to fix, and three pages canonicalized to three
    different URLs are one canonical problem.

    Two normalizations are needed and neither is enough alone. Numbers go
    first, so "1 image(s)" and "3 image(s)" meet; then a trailing
    parenthesis is dropped, so the detail that varies per page goes away
    while an inline "image(s)" survives.
    """
    label = re.sub(r"\d+", "N", message)
    return re.sub(r"\s*\([^)]*\)\s*$", "", label).strip() or label


class SeoSite(models.Model):
    _name = "seo.site"
    _description = "SEO Site (multi-page crawl)"
    _order = "id desc"

    name = fields.Char(string="Site URL", required=True,
                       help="Root URL of the site, e.g. https://example.com")
    max_pages = fields.Integer(
        string="Max pages", default=30,
        help="Upper bound of pages fetched per crawl. Keep it reasonable: "
             "pages are fetched sequentially within the current request.")
    use_sitemap = fields.Boolean(
        string="Use sitemap.xml", default=True,
        help="Seed the crawl with URLs from robots.txt / sitemap.xml.")
    follow_links = fields.Boolean(
        string="Follow internal links", default=True,
        help="Discover pages by following same-site links (BFS).")
    check_links = fields.Boolean(
        string="Check remaining links", default=False,
        help="After the crawl, HEAD-check the discovered-but-not-crawled "
             "URLs to surface broken internal links (slower).")
    auto_crawl_interval = fields.Integer(
        string="Auto-crawl every (days)", default=0,
        help="0 disables scheduled crawls. Otherwise the daily cron "
             "re-crawls the site every N days (and syncs Google data when "
             "a service account is configured), building the score history.")
    last_crawl = fields.Datetime(string="Last crawl", readonly=True)
    discovered_count = fields.Integer(
        string="URLs discovered", readonly=True,
        help="Unique URLs seen during the last crawl (crawled or not).")
    checked_link_count = fields.Integer(
        string="Links checked", readonly=True)
    broken_link_count = fields.Integer(
        string="Broken links", readonly=True,
        help="Broken internal links found beyond the crawled pages.")
    gsc_property = fields.Char(
        string="Search Console property",
        help='Property name in Search Console: "sc-domain:example.com" '
             '(domain property) or "https://www.example.com/" (URL prefix). '
             "Leave empty to auto-detect on first sync.")
    ga4_property_id = fields.Char(
        string="GA4 property ID",
        help="Numeric GA4 property ID (Admin → Property settings), "
             "e.g. 123456789. Leave empty to skip Analytics.")
    google_last_sync = fields.Datetime(
        string="Last Google sync", readonly=True)
    gsc_top_queries = fields.Text(
        string="Top search queries", readonly=True)
    indexed_page_count = fields.Integer(
        compute="_compute_index_stats", string="Indexed pages")
    not_indexed_page_count = fields.Integer(
        compute="_compute_index_stats", string="Not indexed")
    history_ids = fields.One2many(
        "seo.crawl.history", "site_id", string="Crawl history")
    history_count = fields.Integer(
        compute="_compute_history_count", string="Crawls")
    performance_ids = fields.One2many(
        "seo.search.performance", "site_id", string="Daily performance")
    performance_day_count = fields.Integer(
        compute="_compute_performance", string="Days tracked")
    clicks_28d = fields.Integer(
        compute="_compute_performance", string="Clicks (28d)")
    impressions_28d = fields.Integer(
        compute="_compute_performance", string="Impressions (28d)")
    keyword_ids = fields.One2many(
        "seo.keyword", "site_id", string="Tracked keywords")
    competitor_ids = fields.Many2many(
        "seo.site", "seo_site_competitor_rel", "site_id", "competitor_id",
        string="Competitors",
        help="Other sites (crawled the same way) this one is benchmarked "
             "against in the audit report: score, content depth, technical "
             "health, backlinks and AI visibility side by side.")
    competitor_count = fields.Integer(
        compute="_compute_competitor_count", string="Competitor count")
    cannibalization_ids = fields.One2many(
        "seo.cannibalization", "site_id", string="Cannibalized queries")
    cannibalization_count = fields.Integer(
        compute="_compute_insight_counts", string="Cannibalized query count")
    cannibalization_date = fields.Datetime(
        string="Cannibalization checked on", readonly=True)
    link_suggestion_ids = fields.One2many(
        "seo.link.suggestion", "site_id", string="Internal link suggestions")
    link_suggestion_count = fields.Integer(
        compute="_compute_insight_counts", string="Link suggestions")
    link_suggestion_date = fields.Datetime(
        string="Link plan computed on", readonly=True)
    keyword_count = fields.Integer(
        compute="_compute_keyword_count", string="Keywords")
    dfs_location = fields.Char(
        string="SERP location", default="Belgium",
        help="DataForSEO location_name for volumes and live SERPs, "
             'e.g. "Belgium" or "Paris,Ile-de-France,France".')
    dfs_language = fields.Char(
        string="SERP language", default="fr",
        help="DataForSEO language_code, e.g. fr, nl, en.")
    bl_rank = fields.Integer(
        string="Domain rank", readonly=True,
        help="DataForSEO backlink rank of the domain (0-1000).")
    bl_backlinks = fields.Integer(string="Backlinks", readonly=True)
    bl_referring_domains = fields.Integer(
        string="Referring domains", readonly=True)
    bl_referring_pages = fields.Integer(
        string="Referring pages", readonly=True)
    bl_broken_backlinks = fields.Integer(
        string="Broken backlinks", readonly=True)
    bl_dofollow = fields.Integer(string="Dofollow links", readonly=True)
    bl_spam_score = fields.Integer(
        string="Spam score", readonly=True,
        help="Average spam score of the backlink profile (0-100, "
             "lower is better).")
    bl_first_seen = fields.Char(string="First backlink seen", readonly=True)
    bl_date = fields.Datetime(string="Backlinks fetched on", readonly=True)
    brand_name = fields.Char(
        string="Brand name",
        help="The brand to look for in AI answers, e.g. "
             '"Les Trois Chênes". Used by AI Visibility.')
    ai_competitors = fields.Char(
        string="Competitor brands",
        help="Comma-separated competitor brand names for the AI share "
             "of voice comparison.")
    ai_prompt_ids = fields.One2many(
        "seo.ai.prompt", "site_id", string="AI prompts")
    ai_mentions_chatgpt = fields.Integer(
        string="ChatGPT mention prompts", readonly=True,
        help="Prompts where ChatGPT mentions or cites this domain "
             "(DataForSEO LLM Mentions, US/en dataset).")
    ai_mentions_google = fields.Integer(
        string="AI Overview mention prompts", readonly=True)
    ai_mentions_detail = fields.Text(
        string="AI mention prompts", readonly=True)
    ai_share_of_voice = fields.Text(
        string="AI share of voice", readonly=True)
    ai_visibility_date = fields.Datetime(
        string="AI visibility scanned on", readonly=True)
    ai_visibility_pct = fields.Integer(
        compute="_compute_ai_visibility", string="AI visibility (%)",
        help="Share of prompt-explorer results where the brand is "
             "mentioned.")
    ai_cited_pct = fields.Integer(
        compute="_compute_ai_visibility", string="AI citations (%)")
    report_frequency = fields.Selection(
        [("none", "Disabled"), ("weekly", "Weekly"),
         ("monthly", "Monthly")],
        string="Client report", default="none", required=True,
        help="This Odoo instance emails the audit report (PDF + summary) "
             "for this site on schedule — nothing is sent through any "
             "third-party service.")
    report_email = fields.Char(
        string="Report recipients",
        help="Comma-separated email addresses (e.g. the client).")
    report_last_sent = fields.Datetime(
        string="Report last sent", readonly=True)

    @api.depends("ai_prompt_ids.result_ids.brand_mentioned",
                 "ai_prompt_ids.result_ids.domain_cited")
    def _compute_ai_visibility(self):
        for rec in self:
            results = rec.ai_prompt_ids.mapped("result_ids")
            count = len(results)
            rec.ai_visibility_pct = (
                round(100 * len(results.filtered("brand_mentioned")) / count)
                if count else 0)
            rec.ai_cited_pct = (
                round(100 * len(results.filtered("domain_cited")) / count)
                if count else 0)

    @api.depends("history_ids")
    def _compute_history_count(self):
        for rec in self:
            rec.history_count = len(rec.history_ids)

    @api.depends("performance_ids.clicks", "performance_ids.impressions")
    def _compute_performance(self):
        """Headline traffic figures over the last 28 days.

        Search Console only consolidates data after two to three days, so
        the window ends there rather than today — otherwise every visit to
        the form shows a drop that is an artefact of Google's pipeline,
        not of the site.
        """
        cutoff = fields.Date.today() - timedelta(days=31)
        recent_end = fields.Date.today() - timedelta(days=3)
        for rec in self:
            window = rec.performance_ids.filtered(
                lambda p: cutoff <= p.date <= recent_end)
            rec.performance_day_count = len(rec.performance_ids)
            rec.clicks_28d = sum(window.mapped("clicks"))
            rec.impressions_28d = sum(window.mapped("impressions"))

    @api.depends("keyword_ids")
    def _compute_keyword_count(self):
        for rec in self:
            rec.keyword_count = len(rec.keyword_ids)

    @api.depends("competitor_ids")
    def _compute_competitor_count(self):
        for rec in self:
            rec.competitor_count = len(rec.competitor_ids)

    @api.depends("cannibalization_ids", "link_suggestion_ids")
    def _compute_insight_counts(self):
        for rec in self:
            rec.cannibalization_count = len(rec.cannibalization_ids)
            rec.link_suggestion_count = len(rec.link_suggestion_ids)

    def _bare_host(self):
        self.ensure_one()
        host = urlsplit(
            self.name if "://" in (self.name or "")
            else "https://" + (self.name or "")).netloc.lower()
        return host[4:] if host.startswith("www.") else host

    def _dataforseo_credentials(self):
        get_param = self.env["ir.config_parameter"].sudo().get_param
        login = get_param("seo_suite.dataforseo_login")
        password = get_param("seo_suite.dataforseo_password")
        if not login or not password:
            raise UserError(
                "DataForSEO is not configured. Add the API login/password "
                "in SEO → Configuration → Settings (paid service, "
                "https://dataforseo.com).")
        return login, password

    @api.depends("audit_ids.index_verdict")
    def _compute_index_stats(self):
        for rec in self:
            inspected = rec.audit_ids.filtered(lambda a: a.index_verdict)
            rec.indexed_page_count = len(inspected.filtered(
                lambda a: a.index_verdict == "PASS"))
            rec.not_indexed_page_count = len(inspected) - rec.indexed_page_count
    audit_ids = fields.One2many("seo.audit", "site_id", string="Page audits")
    issue_ids = fields.One2many(
        "seo.audit.issue", "site_id", string="Issues")
    site_issues = fields.Text(string="Site-level issues", readonly=True)
    site_issue_count = fields.Integer(string="Site issue count", readonly=True)

    # Domain-level diagnosis (dns_check.py): where the domain lives and
    # whether both host variants actually work. Findings are merged into
    # site_issues so they flow into the client reports unchanged.
    domain_registrar = fields.Char(string="Registrar", readonly=True)
    domain_dns_provider = fields.Char(string="DNS hosted at", readonly=True)
    domain_mail_provider = fields.Char(string="Mail hosted at", readonly=True)
    domain_expires = fields.Date(string="Domain expires", readonly=True)
    domain_dnssec = fields.Boolean(string="DNSSEC", readonly=True)
    domain_last_check = fields.Datetime(string="Last domain check", readonly=True)
    domain_summary = fields.Text(
        string="DNS snapshot", readonly=True,
        help="Raw records and probe results — what nslookup/whois would "
             "tell you, kept here so nobody has to open a terminal.")

    page_count = fields.Integer(compute="_compute_stats", string="Pages crawled")
    error_page_count = fields.Integer(compute="_compute_stats", string="Pages in error")
    issue_count = fields.Integer(compute="_compute_stats", string="Page issues")
    critical_count = fields.Integer(compute="_compute_stats", string="Critical")
    warning_count = fields.Integer(compute="_compute_stats", string="Warnings")
    info_count = fields.Integer(compute="_compute_stats", string="Info")
    score = fields.Integer(
        compute="_compute_stats", string="Score",
        help="Average of page scores (0-100).")
    distinct_issue_count = fields.Integer(
        compute="_compute_stats", string="Distinct defects",
        help="How many *different* defects exist, ignoring how many pages "
             "repeat them. A template flaw shows up on every page but is "
             "one fix — this is the number of things to actually do.")
    top_issue_summary = fields.Text(
        compute="_compute_stats", string="Most repeated defects",
        help="The defects affecting the most pages: fix these templates "
             "first, each one clears dozens of findings at once.")
    avg_response_time = fields.Float(
        compute="_compute_stats", string="Avg response time (s)",
        digits=(6, 2))
    avg_word_count = fields.Integer(
        compute="_compute_stats", string="Avg word count")
    https_pct = fields.Integer(
        compute="_compute_stats", string="HTTPS (%)")
    mobile_pct = fields.Integer(
        compute="_compute_stats", string="Mobile-friendly (%)",
        help="Pages with a viewport meta tag.")
    schema_pct = fields.Integer(
        compute="_compute_stats", string="Structured data (%)",
        help="Pages with at least one schema.org block.")
    indexable_pct = fields.Integer(
        compute="_compute_stats", string="Indexable (%)",
        help="Pages returning 200 without a noindex directive.")

    @api.depends("audit_ids.issue_count", "audit_ids.score",
                 "audit_ids.status_code", "audit_ids.error",
                 "audit_ids.critical_count", "audit_ids.warning_count",
                 "audit_ids.info_count", "audit_ids.response_time",
                 "audit_ids.word_count", "audit_ids.is_https",
                 "audit_ids.viewport", "audit_ids.schema_count",
                 "audit_ids.meta_robots")
    def _compute_stats(self):
        for rec in self:
            audits = rec.audit_ids
            count = len(audits)
            rec.page_count = count
            rec.issue_count = sum(audits.mapped("issue_count"))
            rec.critical_count = sum(audits.mapped("critical_count"))
            rec.warning_count = sum(audits.mapped("warning_count"))
            rec.info_count = sum(audits.mapped("info_count"))
            rec.error_page_count = len(audits.filtered(
                lambda a: a.error or a.status_code >= 400))
            rec.score = (
                round(sum(audits.mapped("score")) / count) if count else 0)
            # "731 problems" reads as 731 things to do; in reality a
            # handful of template defects repeat across a hundred pages.
            # Grouping by the number-free message tells the truth about
            # the workload — and about which template to fix first.
            repeats = Counter(
                _defect_label(issue.message) for issue in rec.issue_ids)
            rec.distinct_issue_count = len(repeats)
            rec.top_issue_summary = "\n".join(
                "%4d pages — %s" % (n, msg)
                for msg, n in repeats.most_common(10)) or "No issue found"
            rec.avg_response_time = (
                sum(audits.mapped("response_time")) / count if count else 0.0)
            rec.avg_word_count = (
                round(sum(audits.mapped("word_count")) / count)
                if count else 0)

            def pct(predicate):
                return round(
                    100 * len(audits.filtered(predicate)) / count
                ) if count else 0

            rec.https_pct = pct(lambda a: a.is_https)
            rec.mobile_pct = pct(lambda a: a.viewport)
            rec.schema_pct = pct(lambda a: a.schema_count > 0)
            rec.indexable_pct = pct(
                lambda a: a.status_code == 200 and not a.error
                and "noindex" not in (a.meta_robots or "").lower())

    def _notify(self, title, message, kind="success"):
        """Toast returned by a button, so no action ever ends in silence.

        A long operation that finishes without a word leaves the user
        wondering whether it ran at all — the Search Console sync filled
        the property field and stayed mute, which read as a failure.
        """
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": title, "message": message,
                       "type": kind, "sticky": False},
        }

    def _crawl_progress_callback(self):
        """Live progress toasts for the person who clicked Crawl.

        A 130-page crawl runs one to two minutes behind a generic spinner;
        this pushes '40/130 pages — about 1 min left' through the bus so
        the wait is measurable. Each send needs a commit (bus messages
        leave post-commit), which is safe here because the crawl writes
        nothing before its final upsert — only under tests it must stay
        silent, as a commit would break their rollback.
        """
        if getattr(threading.current_thread(), "testing", False):
            return None
        state = {"t0": time.monotonic(), "last": 0.0}

        def cb(done, total):
            now = time.monotonic()
            if now - state["last"] < 10 and done != total:
                return
            state["last"] = now
            self.env.user._bus_send("simple_notification", {
                "type": "info", "sticky": False,
                "message": progress_message(
                    done, total, now - state["t0"]),
            })
            self.env.cr.commit()
        return cb

    def action_crawl(self):
        self.ensure_one()
        if not (self.name or "").strip():
            raise UserError("Please enter the site URL to crawl.")
        started = time.monotonic()
        result = crawl(
            self.name,
            max_pages=max(1, self.max_pages or 30),
            use_sitemap=self.use_sitemap,
            follow_links=self.follow_links,
            check_links=self.check_links,
            progress=self._crawl_progress_callback(),
        )
        pages = result["pages"]
        root = pages[0]
        if root["error"] and not root["status"]:
            raise UserError(
                "Could not reach %s: %s" % (self.name, root["error"]))

        # Upsert by URL so Google data (GSC/GA/PSI) survives re-crawls.
        Audit = self.env["seo.audit"]
        existing = {audit.name: audit for audit in self.audit_ids}
        crawled_urls = set()
        to_create = []
        for page in pages:
            vals = Audit._vals_from_page(page)
            crawled_urls.add(page["url"])
            audit = existing.get(page["url"])
            if audit:
                audit.write(vals)
            else:
                to_create.append(
                    dict(vals, name=page["url"], site_id=self.id))
        if to_create:
            Audit.create(to_create)
        self.audit_ids.filtered(
            lambda a: a.name not in crawled_urls).unlink()

        site_issues = analyze_site(pages, result)
        self.write({
            "last_crawl": fields.Datetime.now(),
            "discovered_count": result["discovered"],
            "checked_link_count": result.get("checked_links", 0),
            "broken_link_count": len(result.get("broken_links") or []),
            "site_issues": "\n".join(site_issues) or "No site-level issues",
            "site_issue_count": len(site_issues),
        })
        # Before the history snapshot, so domain findings diff cleanly
        # across crawls like any other site-level issue.
        try:
            self._apply_domain_check()
        except Exception:  # noqa: BLE001 — never let DNS break a crawl
            _logger.exception("Domain check failed for %s", self.name)
        self._create_history_snapshot()
        return self._notify(
            "Crawl finished",
            "%d page(s) in %d s — score %d/100, %d critical, %d warning(s)."
            % (len(pages), round(time.monotonic() - started), self.score,
               self.critical_count, self.warning_count),
            kind="warning" if self.critical_count else "success")

    def _apply_domain_check(self):
        """Run the DNS/registrar diagnosis and store its outcome."""
        self.ensure_one()
        from ..dns_check import check_domain, merge_domain_lines
        res = check_domain(self.name)
        merged, count = merge_domain_lines(self.site_issues, res["issues"])
        f = res["fields"]
        self.write({
            "domain_registrar": f["registrar"],
            "domain_dns_provider": f["dns_provider"],
            "domain_mail_provider": f["mail_provider"],
            "domain_expires": f["expires"] or False,
            "domain_dnssec": f["dnssec"],
            "domain_last_check": fields.Datetime.now(),
            "domain_summary": res["summary"],
            "site_issues": merged,
            "site_issue_count": count,
        })
        return len(res["issues"])

    def action_check_domain(self):
        """Button: diagnose the domain without waiting for a crawl."""
        self.ensure_one()
        found = self._apply_domain_check()
        where = " · ".join(p for p in (
            self.domain_registrar, self.domain_dns_provider) if p)
        return self._notify(
            "Domain checked",
            "%s%s%s" % (
                where or "Records read",
                " — " if where else "",
                "%d finding(s), see the Domain tab." % found if found
                else "nothing wrong found."),
            kind="success" if not found else "warning")

    def _issue_keys(self):
        """Stable identifiers of the current issues, for cross-crawl diffs.

        Numbers are normalized ("Thin content (163 words)" -> "(N words)")
        so a changed count does not read as a new issue.
        """
        self.ensure_one()
        return {
            "%s | %s | %s" % (
                issue.url, issue.category, re.sub(r"\d+", "N", issue.message))
            for issue in self.issue_ids
        }

    def _create_history_snapshot(self):
        """Snapshot the crawl and diff it against the previous snapshot."""
        self.ensure_one()
        History = self.env["seo.crawl.history"]
        previous = History.search(
            [("site_id", "=", self.id)], order="date desc, id desc", limit=1)
        current_issues = self._issue_keys()
        current_urls = set(self.audit_ids.mapped("name"))
        new_issues = resolved_issues = []
        new_pages = removed_pages = []
        if previous:
            try:
                prev_issues = set(json.loads(previous.issues_snapshot or "[]"))
                prev_urls = set(json.loads(previous.urls_snapshot or "[]"))
            except ValueError:
                prev_issues, prev_urls = set(), set()
            new_issues = sorted(current_issues - prev_issues)
            resolved_issues = sorted(prev_issues - current_issues)
            new_pages = sorted(current_urls - prev_urls)
            removed_pages = sorted(prev_urls - current_urls)
        History.create({
            "site_id": self.id,
            "score": self.score,
            "score_delta": self.score - previous.score if previous else 0,
            "page_count": self.page_count,
            "discovered_count": self.discovered_count,
            "error_page_count": self.error_page_count,
            "issue_count": self.issue_count,
            "critical_count": self.critical_count,
            "warning_count": self.warning_count,
            "info_count": self.info_count,
            "site_issue_count": self.site_issue_count,
            "broken_link_count": self.broken_link_count,
            "avg_response_time": self.avg_response_time,
            "avg_word_count": self.avg_word_count,
            "new_issue_count": len(new_issues),
            "resolved_issue_count": len(resolved_issues),
            "new_issues": "\n".join(new_issues),
            "resolved_issues": "\n".join(resolved_issues),
            "new_page_count": len(new_pages),
            "removed_page_count": len(removed_pages),
            "new_pages": "\n".join(new_pages),
            "removed_pages": "\n".join(removed_pages),
            "issues_snapshot": json.dumps(sorted(current_issues)),
            "urls_snapshot": json.dumps(sorted(current_urls)),
        })

    @api.model
    def _cron_crawl(self):
        """Daily cron: re-crawl sites whose interval has elapsed."""
        now = fields.Datetime.now()
        has_google = bool(self.env["ir.config_parameter"].sudo().get_param(
            "seo_suite.google_service_account"))
        for site in self.search([("auto_crawl_interval", ">", 0)]):
            due = (not site.last_crawl or site.last_crawl
                   + timedelta(days=site.auto_crawl_interval) <= now)
            if not due:
                continue
            try:
                site.action_crawl()
                if has_google:
                    try:
                        site.action_sync_google()
                    except Exception:  # noqa: BLE001 — Google is best-effort
                        _logger.exception(
                            "Scheduled Google sync failed for %s", site.name)
                self.env.cr.commit()
            except Exception:  # noqa: BLE001 — never break the whole batch
                _logger.exception("Scheduled crawl failed for %s", site.name)
                self.env.cr.rollback()

    def _google_token(self, scopes):
        """Access token from the configured service account, or UserError."""
        raw = self.env["ir.config_parameter"].sudo().get_param(
            "seo_suite.google_service_account")
        if not raw:
            raise UserError(
                "No Google service account configured. Paste the JSON key "
                "in SEO → Configuration → Settings (see the help there).")
        try:
            info = json.loads(raw)
        except ValueError:
            raise UserError(
                "The configured Google service account is not valid JSON. "
                "Paste the full key file downloaded from Google Cloud.")
        from ..google_api import GoogleApiError, get_access_token
        try:
            return get_access_token(info, scopes), info.get("client_email", "")
        except GoogleApiError as e:
            raise UserError(str(e))

    def _resolve_gsc_property(self, token, email):
        """Configured property, or auto-match from the accessible list."""
        from ..google_api import GoogleApiError, gsc_list_sites
        if self.gsc_property:
            return self.gsc_property
        host = urlsplit(
            self.name if "://" in self.name else "https://" + self.name
        ).netloc.lower()
        bare = host[4:] if host.startswith("www.") else host
        try:
            sites = gsc_list_sites(token)
        except GoogleApiError as e:
            raise UserError(str(e))
        match = ""
        for site_url, _perm in sites:
            if site_url == "sc-domain:" + bare:
                match = site_url
                break
            site_host = urlsplit(site_url).netloc.lower()
            if site_host and site_host in (host, "www." + bare, bare):
                match = match or site_url
        if not match:
            raise UserError(
                "No Search Console property matches %s.\n\nProperties this "
                "service account can read: %s\n\nAdd %s as a user of the "
                "property in Search Console, or fill in the property name "
                "on the site form." % (
                    self.name,
                    ", ".join(s for s, _ in sites) or "(none)",
                    email or "the service account"))
        self.gsc_property = match
        return match

    def action_sync_google(self):
        """Pull Search Console (per page + top queries) and GA4 metrics."""
        self.ensure_one()
        from ..google_api import (
            SCOPE_GA, SCOPE_GSC, GoogleApiError, ga4_run_report,
            gsc_search_analytics)
        token, email = self._google_token([SCOPE_GSC, SCOPE_GA])
        prop = self._resolve_gsc_property(token, email)

        def path_of(url):
            return urlsplit(url).path or "/"

        try:
            page_rows = gsc_search_analytics(token, prop, dimension="page")
            query_rows = gsc_search_analytics(
                token, prop, dimension="query", row_limit=50)
        except GoogleApiError as e:
            raise UserError(str(e))
        by_path = {path_of(row["key"]): row for row in page_rows}
        ga_by_path = {}
        if self.ga4_property_id:
            try:
                ga_by_path = ga4_run_report(
                    token, self.ga4_property_id.strip())
            except GoogleApiError as e:
                raise UserError(
                    "Search Console synced, but GA4 failed: %s" % e)
        for audit in self.audit_ids:
            path = path_of(audit.final_url or audit.name)
            row = by_path.get(path)
            ga = ga_by_path.get(path)
            vals = {
                "gsc_clicks": row["clicks"] if row else 0,
                "gsc_impressions": row["impressions"] if row else 0,
                "gsc_ctr": row["ctr"] if row else 0.0,
                "gsc_position": row["position"] if row else 0.0,
            }
            if ga_by_path:
                vals.update({
                    "ga_views": ga["views"] if ga else 0,
                    "ga_sessions": ga["sessions"] if ga else 0,
                    "ga_users": ga["users"] if ga else 0,
                    "ga_engagement": ga["engagement_rate"] if ga else 0.0,
                })
            audit.write(vals)
        top = [
            "%-50s %6d clicks %8d impr.  CTR %5.1f%%  pos %5.1f" % (
                row["key"][:50], row["clicks"], row["impressions"],
                row["ctr"], row["position"])
            for row in query_rows[:50]
        ]
        self._sync_keywords(token, prop, query_rows)
        self._sync_search_performance(token, prop)
        self.write({
            "google_last_sync": fields.Datetime.now(),
            "gsc_top_queries": "\n".join(top) or "No query data yet",
        })
        with_data = self.audit_ids.filtered(
            lambda a: a.gsc_clicks or a.gsc_impressions)
        return self._notify(
            "Search Console connected",
            "%s — %d page(s) with data, %d clicks and %d impressions over "
            "28 days, %d quer%s collected." % (
                prop, len(with_data), sum(with_data.mapped("gsc_clicks")),
                sum(with_data.mapped("gsc_impressions")), len(query_rows),
                "y" if len(query_rows) == 1 else "ies"))

    # How many of the queries Google reports become tracked keywords on
    # their own. Enough to see the real demand, few enough to keep the
    # list readable and the history table from exploding.
    DISCOVERED_KEYWORDS = 50
    # Search Console keeps 16 months. Asking for 16 months on every sync
    # costs one extra API call and backfills the whole curve the first
    # time, so a site added today still shows a year of history.
    PERFORMANCE_DAYS = 480

    def _sync_search_performance(self, token, prop):
        """Store the daily clicks/impressions curve from Search Console."""
        self.ensure_one()
        from ..google_api import GoogleApiError, gsc_search_analytics
        try:
            rows = gsc_search_analytics(
                token, prop, dimension="date",
                days=self.PERFORMANCE_DAYS, row_limit=self.PERFORMANCE_DAYS)
        except GoogleApiError:
            return 0  # traffic history is a bonus, never a reason to fail
        return self.env["seo.search.performance"]._store_rows(self, rows)

    def _discover_keywords(self, query_rows):
        """Turn the queries Google reports into real keyword records.

        Until now those queries lived in a text blob, which no list, filter
        or graph can read. Creating them as seo.keyword records reuses the
        model that already carries position, clicks, CTR and a history —
        so the trend graph works for discovered queries exactly as it does
        for the ones typed in by hand.

        Keywords are never removed: a query that stops appearing is a fact
        worth keeping, and deleting it would erase its history.
        """
        self.ensure_one()
        known = {k.name.strip().lower() for k in self.keyword_ids}
        fresh = [
            {"site_id": self.id, "name": row["key"].strip(),
             "origin": "discovered"}
            for row in query_rows[:self.DISCOVERED_KEYWORDS]
            if row["key"].strip()
            and row["key"].strip().lower() not in known
        ]
        if fresh:
            self.env["seo.keyword"].create(fresh)
            self.invalidate_recordset(["keyword_ids"])
        return len(fresh)

    def _sync_keywords(self, token, prop, query_rows):
        """Refresh tracked keywords from GSC and add a daily history point."""
        from ..google_api import GoogleApiError, gsc_search_analytics
        from .seo_keyword import POSITION_NOT_FOUND
        self._discover_keywords(query_rows)
        if not self.keyword_ids:
            return
        by_query = {row["key"].lower(): row for row in query_rows}
        try:
            page_rows = gsc_search_analytics(
                token, prop, dimension=["query", "page"], row_limit=1000)
        except GoogleApiError:
            page_rows = []
        best_page = {}
        for row in page_rows:
            query = row["keys"][0].lower()
            if query not in best_page:  # rows come sorted by clicks desc
                best_page[query] = row["keys"][1]
        History = self.env["seo.keyword.history"]
        today_start = fields.Datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0)
        for keyword in self.keyword_ids:
            row = by_query.get(keyword.name.strip().lower())
            vals = {
                "position": row["position"] if row else POSITION_NOT_FOUND,
                "clicks": row["clicks"] if row else 0,
                "impressions": row["impressions"] if row else 0,
                "ctr": row["ctr"] if row else 0.0,
                "best_page": best_page.get(
                    keyword.name.strip().lower(), ""),
                "last_sync": fields.Datetime.now(),
            }
            keyword.write(vals)
            point_vals = {
                "keyword_id": keyword.id,
                "position": vals["position"],
                "clicks": vals["clicks"],
                "impressions": vals["impressions"],
                "ctr": vals["ctr"],
                "page": vals["best_page"],
            }
            today_point = History.search([
                ("keyword_id", "=", keyword.id),
                ("date", ">=", today_start)], limit=1)
            if today_point:
                today_point.write(point_vals)
            else:
                History.create(point_vals)

    def action_fetch_volumes(self):
        """Search volumes / CPC / competition for all tracked keywords
        (DataForSEO, paid)."""
        self.ensure_one()
        if not self.keyword_ids:
            raise UserError("Add keywords to track first (Keywords tab).")
        login, password = self._dataforseo_credentials()
        from ..dataforseo import DataForSeoError, search_volume
        try:
            volumes, cost = search_volume(
                login, password, self.keyword_ids.mapped("name"),
                location=self.dfs_location or "Belgium",
                language=self.dfs_language or "fr")
        except DataForSeoError as e:
            raise UserError(str(e))
        for keyword in self.keyword_ids:
            data = volumes.get(keyword.name.strip().lower())
            if data:
                keyword.write(data)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Volumes updated",
                "message": "%d keyword(s) enriched — cost $%.4f" % (
                    len(self.keyword_ids), cost),
                "type": "success",
            },
        }

    def action_check_indexation(self):
        """Google URL Inspection for every crawled page (quota-limited)."""
        self.ensure_one()
        from ..google_api import (
            SCOPE_GSC, GoogleApiError, gsc_inspect_url)
        token, email = self._google_token([SCOPE_GSC])
        prop = self._resolve_gsc_property(token, email)
        crawled = self.audit_ids.filtered(lambda a: a.audit_date)
        if not crawled:
            raise UserError("Crawl the site first.")
        # Inspect the pages with no verdict yet, so successive runs walk
        # through the whole site instead of re-spending the daily quota on
        # the same first 50 pages. Once everything is covered, refresh the
        # oldest results.
        pending = crawled.filtered(lambda a: not a.index_verdict)
        audits = (pending or crawled.sorted("google_last_crawl"))[:50]
        done = 0
        quota_message = ""
        for audit in audits:
            try:
                result = gsc_inspect_url(
                    token, prop, audit.final_url or audit.name)
            except GoogleApiError as e:
                if "429" in str(e) and done:
                    # Stop without raising so the pages already inspected
                    # keep their results (a raise would roll them back).
                    quota_message = str(e)
                    break
                raise UserError(str(e))
            audit.write({
                "index_verdict": result["verdict"],
                "index_state": result["coverage_state"],
                "google_canonical": result["google_canonical"],
                "google_last_crawl": (
                    result["last_crawl"].replace("T", " ").rstrip("Z")),
            })
            done += 1
        if quota_message:
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": "Indexation partially checked",
                    "message": "Quota reached after %d page(s): %s"
                               % (done, quota_message),
                    "type": "warning",
                    "sticky": True,
                },
            }
        remaining = len(self.audit_ids.filtered(
            lambda a: a.audit_date and not a.index_verdict))
        return self._notify(
            "Indexation checked",
            "%d page(s) inspected — %d indexed, %d not.%s" % (
                done, self.indexed_page_count, self.not_indexed_page_count,
                " %d page(s) left for the next run (daily quota)."
                % remaining if remaining else ""),
            kind="warning" if self.not_indexed_page_count else "success")

    AI_BULK_BATCH = 8  # pages per click, to stay within the request timeout

    def action_ai_suggest_missing_metas(self):
        """AI meta suggestions for every crawled page missing one (batched)."""
        self.ensure_one()
        candidates = self.audit_ids.filtered(
            lambda a: a.status_code == 200 and not a.error
            and not a.meta_description and not a.ai_meta_description)
        if not candidates:
            raise UserError(
                "No page needs a meta description suggestion (all pages "
                "have one, or already have an AI suggestion).")
        batch = candidates[:self.AI_BULK_BATCH]
        for audit in batch:
            audit.action_ai_suggest_meta()
        remaining = len(candidates) - len(batch)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "AI suggestions generated",
                "message": "%d page(s) done%s" % (
                    len(batch),
                    " — %d remaining, click again" % remaining
                    if remaining else ", all pages covered"),
                "type": "success" if not remaining else "warning",
                "sticky": bool(remaining),
            },
        }

    def action_ai_visibility_scan(self):
        """LLM Mentions scan: prompts citing this domain in ChatGPT and
        Google AI Overview, plus brand share of voice vs competitors."""
        self.ensure_one()
        login, password = self._dataforseo_credentials()
        from ..dataforseo import (
            DataForSeoError, llm_mentions_search, llm_share_of_voice)
        host = self._bare_host()
        total_cost = 0.0
        detail = []
        counts = {}
        try:
            for platform, label in (("chat_gpt", "ChatGPT"),
                                    ("google", "Google AI Overview")):
                rows, cost = llm_mentions_search(
                    login, password, host, platform=platform)
                total_cost += cost
                counts[platform] = len(rows)
                detail.append("=== %s — %d prompt(s) mention/cite %s ==="
                              % (label, len(rows), host))
                for row in rows[:20]:
                    detail.append("- %s (AI search volume: %d)"
                                  % (row["question"], row["volume"]))
        except DataForSeoError as e:
            raise UserError(str(e))

        sov_lines = []
        brands = [b.strip() for b in (self.ai_competitors or "").split(",")
                  if b.strip()]
        if self.brand_name and brands:
            try:
                sov, cost = llm_share_of_voice(
                    login, password, [self.brand_name.strip()] + brands)
                total_cost += cost
                total = sum(r["mentions"] for r in sov) or 1
                sov_lines = [
                    "%-40s %6d mentions  (%d%%)" % (
                        r["brand"][:40], r["mentions"],
                        round(100 * r["mentions"] / total))
                    for r in sov]
            except DataForSeoError as e:
                sov_lines = ["Share of voice failed: %s" % e]

        self.write({
            "ai_mentions_chatgpt": counts.get("chat_gpt", 0),
            "ai_mentions_google": counts.get("google", 0),
            "ai_mentions_detail": "\n".join(detail) or "No mentions found",
            "ai_share_of_voice": "\n".join(sov_lines),
            "ai_visibility_date": fields.Datetime.now(),
        })
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "AI visibility scanned",
                "message": "ChatGPT: %d prompt(s), AI Overview: %d — "
                           "cost $%.4f" % (
                               counts.get("chat_gpt", 0),
                               counts.get("google", 0), total_cost),
                "type": "success",
            },
        }

    def action_fetch_backlinks(self):
        """Backlink profile overview via DataForSEO (paid, BYO)."""
        self.ensure_one()
        login, password = self._dataforseo_credentials()
        from ..dataforseo import DataForSeoError, backlinks_summary
        try:
            data, cost = backlinks_summary(
                login, password, self._bare_host())
        except DataForSeoError as e:
            raise UserError(str(e))
        self.write({
            "bl_rank": data["rank"],
            "bl_backlinks": data["backlinks"],
            "bl_referring_domains": data["referring_domains"],
            "bl_referring_pages": data["referring_pages"],
            "bl_broken_backlinks": data["broken_backlinks"],
            "bl_dofollow": data["dofollow"],
            "bl_spam_score": data["spam_score"],
            "bl_first_seen": data["first_seen"],
            "bl_date": fields.Datetime.now(),
        })
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Backlinks fetched",
                "message": "%d backlinks from %d referring domains — "
                           "cost $%.4f" % (
                               data["backlinks"],
                               data["referring_domains"], cost),
                "type": "success",
            },
        }

    def _analytics_summary_html(self):
        """Optional traffic block when the web_analytics module is
        installed and a tracked site matches this host (soft dependency —
        no hard module coupling)."""
        self.ensure_one()
        if "web.analytics.site" not in self.env:
            return ""
        host = self._bare_host()
        candidates = self.env["web.analytics.site"].search([])
        match = candidates.filtered(
            lambda s: host and (
                host in (s.allowed_hosts or "").lower()
                or host in (s.name or "").lower()))[:1]
        if not match:
            return ""
        return (
            "<h3>Traffic (30 days)</h3>"
            "<table cellpadding='4'>"
            "<tr><td>Visitors</td><td><b>%d</b></td>"
            "<td>Pageviews</td><td><b>%d</b></td></tr>"
            "<tr><td>Sessions</td><td><b>%d</b></td>"
            "<td>Bounce rate</td><td><b>%d%%</b></td></tr>"
            "</table>" % (match.visitors_30d, match.pageviews_30d,
                          match.sessions_30d, match.bounce_rate_30d))

    def _report_body_html(self):
        self.ensure_one()
        last = self.history_ids[:1]
        trend = ""
        if last and len(self.history_ids) > 1:
            trend = (" (%+d vs previous crawl — %d issue(s) resolved, "
                     "%d new)" % (last.score_delta,
                                  last.resolved_issue_count,
                                  last.new_issue_count))
        keywords = self.keyword_ids.filtered(
            lambda k: k.position and k.position < 101).sorted("position")[:5]
        keyword_rows = "".join(
            "<tr><td>%s</td><td align='right'>%.1f</td>"
            "<td align='right'>%+.1f</td><td align='right'>%d</td></tr>"
            % (k.name, k.position, k.position_delta, k.clicks)
            for k in keywords)
        keywords_html = (
            "<h3>Tracked keywords</h3><table cellpadding='4'>"
            "<tr><th align='left'>Keyword</th><th>Position</th>"
            "<th>Δ places</th><th>Clicks</th></tr>%s</table>"
            % keyword_rows) if keyword_rows else ""
        return (
            "<h2>SEO report — %(site)s</h2>"
            "<p>Overall score: <b>%(score)d/100</b>%(trend)s<br/>"
            "Last crawl: %(crawl)s — %(pages)d pages, %(issues)d issues "
            "(%(critical)d critical), %(errors)d pages in error, "
            "%(broken)d broken links.<br/>"
            "Indexable: %(indexable)d%% · HTTPS: %(https)d%% · "
            "Mobile-friendly: %(mobile)d%%</p>"
            "%(keywords)s%(analytics)s"
            "<p style='color:#888'>Full details in the attached report. "
            "Sent automatically by SEO Suite.</p>" % {
                "site": self.name, "score": self.score, "trend": trend,
                "crawl": self.last_crawl or "-",
                "pages": self.page_count, "issues": self.issue_count,
                "critical": self.critical_count,
                "errors": self.error_page_count,
                "broken": self.broken_link_count,
                "indexable": self.indexable_pct, "https": self.https_pct,
                "mobile": self.mobile_pct,
                "keywords": keywords_html,
                "analytics": self._analytics_summary_html(),
            })

    def action_send_report(self):
        """Email the audit report (PDF attached) to the configured
        recipients — sent by this Odoo instance, per site."""
        self.ensure_one()
        if not self.report_email:
            raise UserError(
                "Set the report recipients on the site first.")
        if not self.last_crawl:
            raise UserError("Crawl the site at least once first.")
        # paying clients get the complete report (recommendations included)
        report = self.env.ref("seo_suite.action_report_seo_site_full")
        attachments = []
        try:
            content, report_type = self.env["ir.actions.report"]\
                ._render_qweb_pdf(report, res_ids=self.ids)
        except Exception:  # noqa: BLE001 — e.g. wkhtmltopdf missing
            content, report_type = self.env["ir.actions.report"]\
                ._render_qweb_html(report, res_ids=self.ids)
        extension = "pdf" if report_type == "pdf" else "html"
        attachment = self.env["ir.attachment"].create({
            "name": "seo-report-%s.%s" % (
                fields.Date.to_string(fields.Date.today()), extension),
            "raw": content,
            "res_model": self._name,
            "res_id": self.id,
        })
        attachments.append(attachment.id)
        self.env["mail.mail"].sudo().create({
            "subject": "SEO report — %s — score %d/100" % (
                self.name, self.score),
            "email_to": self.report_email,
            "body_html": self._report_body_html(),
            "attachment_ids": [(6, 0, attachments)],
        }).send()
        self.report_last_sent = fields.Datetime.now()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Report sent",
                "message": "Emailed to %s (%s attached)." % (
                    self.report_email, extension.upper()),
                "type": "success",
            },
        }

    @api.model
    def _cron_send_reports(self):
        """Daily cron: email due weekly/monthly client reports."""
        now = fields.Datetime.now()
        deltas = {"weekly": timedelta(days=7),
                  "monthly": timedelta(days=30)}
        sites = self.search([("report_frequency", "in", list(deltas)),
                             ("report_email", "!=", False)])
        for site in sites:
            due = (not site.report_last_sent
                   or site.report_last_sent
                   + deltas[site.report_frequency] <= now)
            if not due or not site.last_crawl:
                continue
            try:
                site.action_send_report()
                self.env.cr.commit()
            except Exception:  # noqa: BLE001 — never break the batch
                _logger.exception(
                    "Scheduled report failed for %s", site.name)
                self.env.cr.rollback()

    def action_view_audits(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Page audits",
            "res_model": "seo.audit",
            "view_mode": "list,form",
            "domain": [("site_id", "=", self.id)],
            "context": {"default_site_id": self.id},
        }

    def action_view_issues(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Issues",
            "res_model": "seo.audit.issue",
            "view_mode": "list",
            "domain": [("site_id", "=", self.id)],
            "context": {"search_default_group_category": 1},
        }

    def action_view_performance(self):
        """Stat button: the Search Console traffic curve for this site."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Search traffic — %s" % self.name,
            "res_model": "seo.search.performance",
            "view_mode": "graph,pivot,list",
            "domain": [("site_id", "=", self.id)],
            # Same reason as the crawl history: a day Google has no data
            # for is not a day with zero clicks.
            "context": {"default_site_id": self.id, "fill_temporal": False},
        }

    def action_view_history(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Crawl history",
            "res_model": "seo.crawl.history",
            "view_mode": "graph,list,form",
            "domain": [("site_id", "=", self.id)],
            # fill_temporal makes the graph invent a zero for every day
            # without a crawl, so a site measured twice a week looks like
            # it collapses and recovers between measurements. A score is
            # only known on the days it was measured: join those points.
            "context": {"default_site_id": self.id, "fill_temporal": False},
        }

    def _report_issue_groups(self):
        """Issues grouped by category, most severe first — the skeleton of
        the action plan in the printed report."""
        self.ensure_one()
        labels = dict(
            self.env["seo.audit.issue"]._fields["category"].selection)
        groups = {}
        for issue in self.issue_ids:
            group = groups.setdefault(issue.category, {
                "category": labels.get(issue.category, issue.category),
                "count": 0, "critical": 0, "warning": 0, "info": 0,
                "pages": set(),
            })
            group["count"] += 1
            group[issue.severity] += 1
            group["pages"].add(issue.audit_id.id)
        result = []
        for group in groups.values():
            group["page_count"] = len(group.pop("pages"))
            result.append(group)
        result.sort(key=lambda g: (-g["critical"], -g["warning"], -g["count"]))
        return result

    _SEV_ORDER = {"critical": 0, "warning": 1, "info": 2}

    def _report_path(self, url):
        """Short path of a page URL for the printed report — the domain is
        already in the report header, repeating it 50 times is noise.

        Works off urlsplit rather than a prefix match: a site declared as
        https://example.com is very often crawled as https://www.example.com
        (or the other way round), and a plain startswith would then leave
        the full URL in every row."""
        if not url:
            return ""
        parts = urlsplit(url)
        if not parts.netloc:
            return url
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        # keep the host when the page is off-domain (rare but possible)
        if self._bare_host() and parts.netloc.lower().replace(
                "www.", "") != self._bare_host():
            return parts.netloc + path
        return path

    def _report_top_issues(self, limit=12):
        """Recurring issues across the whole site, worst first — the
        'fix these first' list of the printed report. Issues whose message
        only differs by a number ("Low text/HTML ratio (7%)" vs "(6%)")
        are counted together."""
        self.ensure_one()
        groups = {}
        for issue in self.issue_ids:
            key = re.sub(r"[\d.,]+", "#", issue.message or "")
            group = groups.setdefault(key, {
                "messages": set(), "severity": issue.severity,
                "how_to_fix": issue.how_to_fix, "pages": set()})
            group["messages"].add(issue.message)
            group["pages"].add(issue.audit_id.id)
            if self._SEV_ORDER[issue.severity] < \
                    self._SEV_ORDER[group["severity"]]:
                group["severity"] = issue.severity
        result = []
        for group in groups.values():
            messages = group.pop("messages")
            label = next(iter(messages))
            if len(messages) > 1:
                # the numbers vary per page -> strip the specifics
                label = re.sub(r"\s*\([^)]*\)", "", label)
                label = re.sub(r"^\d+\s*", "", label).strip()
                label = label[:1].upper() + label[1:]
            group["message"] = label
            group["page_count"] = len(group.pop("pages"))
            result.append(group)
        result.sort(key=lambda g: (
            self._SEV_ORDER[g["severity"]], -g["page_count"]))
        return result[:limit]

    def _report_page_rows(self, max_issues=3):
        """Page-detail rows for the printed report: only pages that need
        work, worst first, at most `max_issues` issue lines each — the full
        list lives in the app, the PDF is a summary."""
        self.ensure_one()
        rows = []
        for audit in self.audit_ids.sorted(key=lambda a: (a.score, a.name)):
            if not audit.issue_ids and not audit.error \
                    and audit.status_code < 400:
                continue
            issues = sorted(audit.issue_ids,
                            key=lambda i: self._SEV_ORDER[i.severity])
            rows.append({
                "path": self._report_path(audit.name),
                "status": audit.status_code,
                "score": audit.score,
                "error": audit.error,
                "issues": [{"message": i.message, "severity": i.severity}
                           for i in issues[:max_issues]],
                "more": max(0, len(issues) - max_issues),
            })
        return rows

    def _report_clean_pages(self):
        """Paths of the audited pages with nothing to report — one
        reassuring green line instead of empty table rows."""
        self.ensure_one()
        return [self._report_path(a.name) for a in self.audit_ids.sorted("name")
                if not a.issue_ids and not a.error and a.status_code < 400]

    # ------------------------------------------------------------------
    # Cannibalization
    # ------------------------------------------------------------------

    def _cannibalization_advice(self, winner, challengers, severity):
        """Plain-English decision for one cannibalized query."""
        self.ensure_one()
        challenger_urls = ", ".join(
            self._report_path(c["page"]) for c in challengers[:3])
        keep = self._report_path(winner["page"])
        if severity == "high":
            return (
                "Consolidate: %s is the strongest page (%d impressions). "
                "Merge the useful content of %s into it, then 301-redirect "
                "them — or at minimum de-optimize their titles/H1 for this "
                "query and link them to %s with this query as anchor."
                % (keep, winner["impressions"], challenger_urls, keep))
        if severity == "medium":
            return (
                "Clarify the intent: keep %s as the page targeting this "
                "query and rewrite the title/H1 of %s around their own "
                "angle, then link them to %s."
                % (keep, challenger_urls, keep))
        return (
            "Watch: %s clearly dominates. Just make sure %s does not start "
            "targeting the same query in its title and H1."
            % (keep, challenger_urls))

    def action_check_cannibalization(self):
        """Ask Search Console for query x page and flag the queries where
        several of our own pages compete."""
        self.ensure_one()
        from ..google_api import (
            SCOPE_GSC, GoogleApiError, gsc_search_analytics)
        token, email = self._google_token([SCOPE_GSC])
        prop = self._resolve_gsc_property(token, email)
        try:
            rows = gsc_search_analytics(
                token, prop, dimension=["query", "page"], days=28,
                row_limit=5000)
        except GoogleApiError as e:
            raise UserError(str(e))
        records = self.env["seo.cannibalization"]._build(self, rows)
        self.cannibalization_date = fields.Datetime.now()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "type": "success" if records else "info",
                "message": (
                    "%d cannibalized quer%s found (%d high severity)."
                    % (len(records), "y" if len(records) == 1 else "ies",
                       len(records.filtered(
                           lambda r: r.severity == "high")))
                ) if records else
                "No cannibalization detected — every query has one clear "
                "landing page.",
                "next": {"type": "ir.actions.act_window_close"},
            },
        }

    # ------------------------------------------------------------------
    # Internal linking
    # ------------------------------------------------------------------

    # words that carry no topic and would make a meaningless anchor text
    STOP_ANCHORS = {
        "page", "site", "home", "accueil", "plus", "tout", "tous", "toute",
        "avec", "pour", "dans", "vous", "nous", "votre", "notre", "cette",
        "sont", "être", "avoir", "faire", "aussi", "ainsi", "alors",
        "maintenant", "aujourd", "toujours", "jamais", "encore", "déjà",
        "bien", "très", "peut", "peuvent", "doit", "doivent", "sans",
        "leur", "leurs", "elles", "ceux", "celle", "celles", "chaque",
        "https", "http", "www", "com", "the", "and", "for", "with",
        "your", "our", "this", "that", "from", "have", "will", "more",
        "also", "here", "there", "when", "what", "which", "about",
    }

    @classmethod
    def _keyword_set(cls, audit):
        """Topic tokens of a page, from its stored top keywords."""
        tokens = set()
        for chunk in (audit.top_keywords or "").split(","):
            word = chunk.split("(")[0].strip().lower()
            if len(word) > 3 and word not in cls.STOP_ANCHORS:
                tokens.add(word)
        return tokens

    def action_suggest_internal_links(self, limit=25):
        """Cross the internal link graph, the internal PageRank and the
        Search Console demand to propose concrete links to add."""
        self.ensure_one()
        audits = self.audit_ids.filtered(
            lambda a: a.status_code and a.status_code < 400 and not a.error)
        if len(audits) < 3:
            raise UserError(
                "Crawl the site first — internal linking needs at least a "
                "few pages to work with.")
        if not self._has_link_graph():
            raise UserError(
                "This crawl predates the internal link graph. Re-crawl the "
                "site, then run the suggestions again.")
        topics = {a.id: self._keyword_set(a) for a in audits}
        # how many pages use each token: a word present everywhere ("contact",
        # "facturation" in a billing-software site) makes a useless anchor,
        # the rarer shared word is the one that actually describes the target
        spread = Counter(token for tokens in topics.values()
                         for token in tokens)
        existing = {
            a.id: set((a.outlinks or "").splitlines()) for a in audits}
        median_inbound = sorted(a.inbound_links for a in audits)[
            len(audits) // 2]
        # targets: pages under-supported internally, demand or depth first
        targets = audits.filtered(
            lambda a: a.inbound_links <= max(1, median_inbound // 2)
            or (a.click_depth or 0) >= 4)
        sources = audits.sorted(key=lambda a: -a.link_score)[:60]
        suggestions = []
        for target in targets:
            target_topics = topics[target.id]
            if not target_topics:
                continue
            # an anchor should describe the destination: prefer words from
            # the target's own title over generic body vocabulary
            title_words = {
                word.lower()
                for word in re.findall(r"[^\W\d_]{4,}", target.title or "")
            } - self.STOP_ANCHORS
            for source in sources:
                if source.id == target.id:
                    continue
                if target.name in existing.get(source.id, ()):
                    continue  # the link already exists
                shared = target_topics & topics[source.id]
                if len(shared) < 2:
                    continue
                score = (
                    source.link_score
                    + min(target.gsc_impressions, 500) / 10.0
                    + 10 * len(shared)
                    + 5 * max(0, (target.click_depth or 0) - 3)
                    - 3 * target.inbound_links)
                anchor = min(shared & title_words or shared,
                             key=lambda t: (spread[t], -len(t)))
                reasons = []
                if target.gsc_impressions:
                    reasons.append(
                        "the target already gets %d impressions but only %d "
                        "internal link(s)"
                        % (target.gsc_impressions, target.inbound_links))
                else:
                    reasons.append(
                        "the target has only %d internal link(s)"
                        % target.inbound_links)
                if (target.click_depth or 0) >= 4:
                    reasons.append(
                        "it sits %d clicks from the homepage"
                        % target.click_depth)
                reasons.append(
                    "the source has strong internal authority (%d/100) and "
                    "shares the topic: %s"
                    % (source.link_score, ", ".join(sorted(shared)[:4])))
                suggestions.append({
                    "site_id": self.id,
                    "source_url": source.name,
                    "target_url": target.name,
                    "anchor": anchor,
                    "reason": " ; ".join(reasons) + ".",
                    "source_link_score": source.link_score,
                    "target_inbound": target.inbound_links,
                    "target_impressions": target.gsc_impressions,
                    "score": int(score),
                    "date": fields.Datetime.now(),
                })
        # keep the best suggestions, at most two per target so the plan
        # spreads over the site instead of piling up on one page
        suggestions.sort(key=lambda s: -s["score"])
        per_target, kept = {}, []
        for suggestion in suggestions:
            seen = per_target.get(suggestion["target_url"], 0)
            if seen >= 2:
                continue
            per_target[suggestion["target_url"]] = seen + 1
            kept.append(suggestion)
            if len(kept) >= limit:
                break
        self.link_suggestion_ids.unlink()
        self.env["seo.link.suggestion"].create(kept)
        self.link_suggestion_date = fields.Datetime.now()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "type": "success" if kept else "info",
                "message": (
                    "%d internal link(s) suggested." % len(kept) if kept else
                    "No suggestion: the internal linking is already even "
                    "across the crawled pages."),
                "next": {"type": "ir.actions.act_window_close"},
            },
        }

    def _has_link_graph(self):
        """Whether the stored crawl carries the internal link graph.

        Crawls made before the graph was recorded have inbound_links = 0
        everywhere, which would otherwise read as "every page is orphaned"."""
        self.ensure_one()
        return any(a.inbound_links or a.outlinks for a in self.audit_ids)

    def _orphan_pages(self):
        """Crawled pages no other page links to — reachable only through
        the sitemap, so they get no internal ranking signal at all."""
        self.ensure_one()
        if not self._has_link_graph():
            return self.env["seo.audit"]
        return self.audit_ids.filtered(
            lambda a: a.status_code == 200 and not a.error
            and not a.inbound_links)

    def _report_link_suggestions(self, limit=12):
        self.ensure_one()
        return [{
            "source": self._report_path(s.source_url),
            "target": self._report_path(s.target_url),
            "anchor": s.anchor or "",
            "reason": s.reason or "",
        } for s in self.link_suggestion_ids[:limit]]

    def _report_cannibalization_rows(self, limit=10):
        self.ensure_one()
        return [{
            "query": c.query,
            "severity": c.severity,
            "page_count": c.page_count,
            "impressions": c.impressions,
            "clicks": c.clicks,
            "pages": [self._report_path(line.split(" — ")[0])
                      + (" — " + line.split(" — ")[1]
                         if " — " in line else "")
                      for line in (c.detail or "").splitlines()],
            "recommendation": c.recommendation or "",
        } for c in self.cannibalization_ids[:limit]]

    def action_submit_all_unindexed(self):
        """Push every page Google has not indexed to IndexNow, and lift the
        Odoo noindex on those that carry one."""
        self.ensure_one()
        pending = self.audit_ids.filtered(
            lambda a: not a.is_indexed and a.status_code == 200
            and not a.error)
        if not pending:
            raise UserError(
                "Nothing to submit: every crawled page is already indexed, "
                "or the indexation has not been checked yet — run Check "
                "indexation first.")
        return pending.action_submit_index()

    def _report_site_issue_lines(self):
        """Site-level issues split into a label and its (shortened) URLs —
        the raw text blob wraps into an unreadable wall in a PDF."""
        self.ensure_one()
        lines = []
        for raw in (self.site_issues or "").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            at = raw.find("http")
            if at <= 0:
                lines.append({"label": raw, "urls": ""})
                continue
            urls = [self._report_path(part)
                    for part in re.split(r"[,\s]+", raw[at:])
                    if part.startswith("http")]
            lines.append({"label": raw[:at].rstrip(" :,-—"),
                          "urls": " · ".join(urls)})
        return lines

    def _report_keyword_buckets(self):
        """Tracked keywords grouped by opportunity level for the complete
        report — where to push first."""
        self.ensure_one()
        buckets = [
            ("Almost on the podium (positions 4-10)",
             "Quick wins: strengthen internal links to the target page and "
             "refresh its content — a small push can reach the top 3.", 4, 10),
            ("Page 2 (positions 11-20)",
             "One good optimization away from page 1: rewrite title/meta, "
             "deepen the content, add internal links.", 11, 20),
            ("Visible (positions 21-50)",
             "Longer-term work: dedicated content and backlinks.", 21, 50),
        ]
        result = []
        for label, advice, lo, hi in buckets:
            keywords = self.keyword_ids.filtered(
                lambda k: k.position and lo <= k.position <= hi
            ).sorted("position")
            if keywords:
                result.append({"label": label, "advice": advice, "keywords": [{
                    "name": k.name, "position": k.position,
                    "volume": k.volume, "clicks": k.clicks,
                    "best_page": self._report_path(k.best_page)
                    if k.best_page else "",
                } for k in keywords]})
        return result

    # metric label, field, lower_is_better, formatter
    _BENCHMARK_METRICS = [
        ("Overall SEO score", "score", False, "%d/100"),
        ("Pages crawled", "page_count", False, "%d"),
        ("Avg words per page", "avg_word_count", False, "%d"),
        ("Issues per page", "_issues_per_page", True, "%.1f"),
        ("Indexable pages", "indexable_pct", False, "%d%%"),
        ("HTTPS", "https_pct", False, "%d%%"),
        ("Mobile-friendly", "mobile_pct", False, "%d%%"),
        ("Structured data", "schema_pct", False, "%d%%"),
        ("Avg response time", "avg_response_time", True, "%.2fs"),
        ("Domain rank", "bl_rank", False, "%d"),
        ("Referring domains", "bl_referring_domains", False, "%d"),
        ("AI visibility", "ai_visibility_pct", False, "%d%%"),
    ]

    def _benchmark_value(self, field):
        self.ensure_one()
        if field == "_issues_per_page":
            return (float(self.issue_count) / self.page_count
                    if self.page_count else 0.0)
        return self[field]

    def action_crawl_competitors(self):
        """Crawl every linked competitor so the benchmark is up to date."""
        self.ensure_one()
        competitors = self.competitor_ids
        if not competitors:
            raise UserError(
                "No competitor linked yet. Add the competitors' sites in the "
                "Competitors tab (they are regular SEO sites: crawl them and "
                "the audit report will compare you to them).")
        for competitor in competitors:
            competitor.action_crawl()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "type": "success",
                "message": "%d competitor site(s) re-crawled." % len(
                    competitors),
                "next": {"type": "ir.actions.act_window_close"},
            },
        }

    def _report_benchmark(self, limit=4):
        """Us vs the competitors, metric by metric — the section that turns
        an audit into a competitive positioning.

        Only competitors that have actually been crawled are included: an
        empty site would fake a win on every row."""
        self.ensure_one()
        competitors = self.competitor_ids.filtered(
            lambda c: c.page_count and c.id != self.id)[:limit]
        if not competitors:
            return {}
        rows, wins = [], 0
        for label, field, lower_better, fmt in self._BENCHMARK_METRICS:
            ours = self._benchmark_value(field)
            theirs = [c._benchmark_value(field) for c in competitors]
            # skip metrics nobody measured (e.g. backlinks without an API key)
            if not ours and not any(theirs):
                continue
            values = [ours] + theirs
            best = min(values) if lower_better else max(values)
            # decide on the displayed values, not the raw ones: two sites
            # both printed "0.16s" must not have one crowned over a
            # difference the reader cannot see
            shown = [fmt % value for value in values]
            best_shown = fmt % best
            contested = len(set(shown)) > 1  # nobody "wins" a tie
            we_win = contested and shown[0] == best_shown
            if we_win:
                wins += 1
            rows.append({
                "label": label,
                "ours": shown[0],
                "we_win": we_win,
                "theirs": [{"value": value,
                            "best": contested and value == best_shown}
                           for value in shown[1:]],
            })
        scores = sorted([self.score] + [c.score for c in competitors],
                        reverse=True)
        rank = scores.index(self.score) + 1
        ordinal = {1: "1st", 2: "2nd", 3: "3rd"}.get(rank, "%dth" % rank)
        ahead = ["%s (+%d)" % (c._bare_host() or c.name, self.score - c.score)
                 for c in competitors if self.score > c.score]
        behind = ["%s (−%d)" % (c._bare_host() or c.name, c.score - self.score)
                  for c in competitors if c.score > self.score]
        # the sentence a reader must not have to reconstruct from the table
        verdict = "%s of %d" % (ordinal, len(competitors) + 1)
        if ahead:
            verdict += " — ahead of %s" % ", ".join(ahead)
        if behind:
            verdict += "%s behind %s" % (
                "," if ahead else " —", ", ".join(behind))
        verdict += "."
        # a site whose crawl hit its own page budget has more pages than we
        # measured: saying otherwise would fake a "we publish more" win
        capped = [site._bare_host() or site.name
                  for site in list(competitors) + [self]
                  if site.max_pages and site.page_count >= site.max_pages]
        return {
            "competitors": [{
                "name": c._bare_host() or c.name, "score": c.score,
            } for c in competitors],
            "rows": rows,
            "wins": wins,
            "total": len(rows),
            "rank": rank,
            "field_size": len(competitors) + 1,
            "capped": capped,
            "verdict": verdict,
            "strengths": [r["label"] for r in rows if r["we_win"]],
            "weaknesses": [r["label"] for r in rows
                           if not r["we_win"]
                           and any(cell["best"] for cell in r["theirs"])],
        }

    def _report_ai_meta_rows(self, limit=15):
        """Stored AI title/meta suggestions not applied yet — the
        ready-to-use deliverable of the complete report."""
        self.ensure_one()
        rows = []
        for audit in self.audit_ids.sorted(key=lambda a: (a.score, a.name)):
            if not (audit.ai_title or audit.ai_meta_description):
                continue
            rows.append({
                "path": self._report_path(audit.name),
                "title": audit.ai_title or "",
                "meta": audit.ai_meta_description or "",
            })
            if len(rows) >= limit:
                break
        return rows
