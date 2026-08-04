/**
 * Security_Guard — Athena Protocol watchdog worker.
 *
 * WHAT THIS IS (and what it is not):
 * A Notion Worker runs on Notion's servers, not on TheNewBeast. It CANNOT
 * reach into your machine to restart the sniper or run a backtest directly.
 * So the loop is inverted — your machine pushes out, the worker watches:
 *
 *   1. Local watchdog (send_heartbeat.ps1) POSTs health JSON  ->  athenaHeartbeat
 *   2. Local EOD job commits guard_reports/backtests.json      ->  GitHub
 *   3. backtestsDaily sync pulls that file once a day          ->  Notion database
 *   4. guardStatus tool lets Notion AI answer "how is Athena?" ->  you, in Notion
 *
 * The actual restarting/backtesting stays local (School\athena_watchdog.ps1).
 * This worker is the always-on record keeper and alarm bell on top of it.
 */

import crypto from "crypto";
import { Worker, WebhookVerificationError } from "@notionhq/workers";
import * as Builder from "@notionhq/workers/builder";
import * as Schema from "@notionhq/workers/schema";
import { j } from "@notionhq/workers/schema-builder";

const worker = new Worker();
export default worker;

// ---------------------------------------------------------------------------
// Config — where the daily report lives
// ---------------------------------------------------------------------------

const GH_OWNER = "afairman1927";
const GH_REPO = "athena-rustv2";
const GH_BRANCH = "master";
const REPORT_PATH = "School/guard_reports/backtests.json";

/** One row of School\guard_reports\backtests.json */
type BacktestRun = {
	runId: string;
	date: string; // YYYY-MM-DD
	strategy: string;
	trades: number;
	winRate: number; // 0..1
	sharpe: number;
	pnl: number;
	verdict?: string; // "Improved" | "Flat" | "Degraded"
	notes?: string;
};

// GitHub REST allows 5,000 req/hr authenticated. We need ~1/day, so this is
// deliberately far under the ceiling — a pacer is required for every sync
// that calls an external API.
const github = worker.pacer("githubApi", {
	allowedRequests: 30,
	intervalMs: 60_000,
});

/** Pull the report file from the private repo via the GitHub contents API. */
async function fetchBacktestReport(): Promise<BacktestRun[]> {
	const token = process.env.GITHUB_TOKEN;
	if (!token) {
		throw new Error(
			"GITHUB_TOKEN is not set. Run: ntn workers env set GITHUB_TOKEN=<token>",
		);
	}

	await github.wait();

	const url =
		`https://api.github.com/repos/${GH_OWNER}/${GH_REPO}/contents/` +
		`${REPORT_PATH}?ref=${GH_BRANCH}`;

	const res = await fetch(url, {
		headers: {
			Authorization: `Bearer ${token}`,
			Accept: "application/vnd.github.raw+json",
			"User-Agent": "athena-security-guard",
		},
	});

	// No report yet is a normal state on day one, not an error.
	if (res.status === 404) return [];
	if (!res.ok) {
		throw new Error(`GitHub API ${res.status}: ${await res.text()}`);
	}

	const parsed: unknown = JSON.parse(await res.text());
	return Array.isArray(parsed) ? (parsed as BacktestRun[]) : [];
}

// ---------------------------------------------------------------------------
// Database — the daily training record
// ---------------------------------------------------------------------------

const backtests = worker.database("backtests", {
	type: "managed",
	initialTitle: "Athena Backtests",
	primaryKeyProperty: "Run ID",
	schema: {
		properties: {
			Run: Schema.title(),
			"Run ID": Schema.richText(),
			Date: Schema.date(),
			Strategy: Schema.richText(),
			Trades: Schema.number(),
			"Win Rate": Schema.number("percent"),
			Sharpe: Schema.number(),
			PnL: Schema.number("dollar"),
			Verdict: Schema.select([
				{ name: "Improved", color: "green" },
				{ name: "Flat", color: "yellow" },
				{ name: "Degraded", color: "red" },
			]),
			Notes: Schema.richText(),
		},
	},
});

// ---------------------------------------------------------------------------
// Sync — runs every day on its own, no babysitting
// ---------------------------------------------------------------------------

worker.sync("backtestsDaily", {
	database: backtests,
	mode: "replace",
	schedule: "1d",
	execute: async () => {
		const runs = await fetchBacktestReport();

		return {
			changes: runs.map((run) => ({
				type: "upsert" as const,
				key: run.runId,
				properties: {
					Run: Builder.title(`${run.date} — ${run.strategy}`),
					"Run ID": Builder.richText(run.runId),
					Date: Builder.date(run.date),
					Strategy: Builder.richText(run.strategy),
					Trades: Builder.number(run.trades),
					"Win Rate": Builder.number(run.winRate),
					Sharpe: Builder.number(run.sharpe),
					PnL: Builder.number(run.pnl),
					Verdict: Builder.select(run.verdict ?? "Flat"),
					Notes: Builder.richText(run.notes ?? ""),
				},
			})),
			hasMore: false,
		};
	},
});

// ---------------------------------------------------------------------------
// Webhook — the heartbeat from TheNewBeast
// ---------------------------------------------------------------------------

type Heartbeat = {
	host: string;
	timestamp: string;
	sniperUp: boolean;
	brainUp: boolean;
	gatewayUp: boolean;
	restarts?: string[];
	lastBacktest?: string;
};

/**
 * The webhook URL already contains a secret path segment, but anyone who ever
 * sees that URL could replay it. HMAC over the raw body means a leaked URL
 * alone is not enough to forge a heartbeat.
 */
function verifyAthenaSignature(
	rawBody: string,
	headers: Record<string, string>,
): void {
	const secret = process.env.ATHENA_WEBHOOK_SECRET;
	if (!secret) {
		throw new WebhookVerificationError("ATHENA_WEBHOOK_SECRET not configured");
	}

	const signature = headers["x-athena-signature"];
	if (!signature?.startsWith("sha256=")) {
		throw new WebhookVerificationError("Missing x-athena-signature header");
	}

	const expected = `sha256=${crypto
		.createHmac("sha256", secret)
		.update(rawBody)
		.digest("hex")}`;

	// Length check first — timingSafeEqual throws on mismatched lengths.
	if (signature.length !== expected.length) {
		throw new WebhookVerificationError("Invalid signature");
	}
	if (
		!crypto.timingSafeEqual(Buffer.from(signature), Buffer.from(expected))
	) {
		throw new WebhookVerificationError("Invalid signature");
	}
}

worker.webhook("athenaHeartbeat", {
	title: "Athena Heartbeat",
	description:
		"Receives health pings from the local Athena stack (sniper, brain, gateway).",
	execute: async (events) => {
		for (const event of events) {
			verifyAthenaSignature(event.rawBody, event.headers);

			const hb = event.body as Heartbeat;
			const down: string[] = [];
			if (!hb.sniperUp) down.push("sniper");
			if (!hb.brainUp) down.push("brain");
			if (!hb.gatewayUp) down.push("gateway");

			if (down.length > 0) {
				console.error(
					`[ALARM] ${hb.host} @ ${hb.timestamp} — DOWN: ${down.join(", ")}` +
						(hb.restarts?.length
							? ` | local restarts attempted: ${hb.restarts.join(", ")}`
							: ""),
				);
			} else {
				console.log(
					`[OK] ${hb.host} @ ${hb.timestamp} — all green` +
						(hb.lastBacktest ? ` | last backtest: ${hb.lastBacktest}` : ""),
				);
			}
		}
	},
});

// ---------------------------------------------------------------------------
// Tool — so you can just ask Notion AI how the bot is doing
// ---------------------------------------------------------------------------

worker.tool("guardStatus", {
	title: "Athena Guard Status",
	description:
		"Summarizes recent Athena backtest runs: streak, average Sharpe, " +
		"win rate, and whether training is improving or degrading.",
	schema: j.object({
		days: j
			.integer()
			.describe("How many recent runs to summarize. Defaults to 7."),
	}),
	execute: async ({ days }) => {
		const lookback = days && days > 0 ? days : 7;
		const all = await fetchBacktestReport();

		if (all.length === 0) {
			return "No backtest runs recorded yet. Once the local EOD job commits School/guard_reports/backtests.json, runs will appear here.";
		}

		const recent = [...all]
			.sort((a, b) => b.date.localeCompare(a.date))
			.slice(0, lookback);

		const avg = (xs: number[]) =>
			xs.reduce((s, x) => s + x, 0) / (xs.length || 1);

		const sharpe = avg(recent.map((r) => r.sharpe));
		const winRate = avg(recent.map((r) => r.winRate));
		const pnl = recent.reduce((s, r) => s + r.pnl, 0);
		const degraded = recent.filter((r) => r.verdict === "Degraded").length;

		return [
			`Athena — last ${recent.length} run(s), ${recent[recent.length - 1].date} to ${recent[0].date}`,
			`Avg Sharpe:   ${sharpe.toFixed(2)}`,
			`Avg win rate: ${(winRate * 100).toFixed(1)}%`,
			`Total PnL:    ${pnl.toFixed(2)}`,
			`Degraded runs: ${degraded} of ${recent.length}`,
			degraded > recent.length / 2
				? "VERDICT: training is going backwards — check the brain overrides."
				: "VERDICT: holding or improving.",
		].join("\n");
	},
});
