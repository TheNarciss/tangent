import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { getLocale, t } from "@/i18n";
import { clearProfile } from "@/lib/profile";
import { disablePush } from "@/native/push";
import { clearWidgetSnapshot } from "@/native/widget";

export const API_URL =
  (import.meta.env.VITE_API_URL as string | undefined) ?? "http://localhost:8000/api";
// Backend root (without /api). Used for the Powens initiate/callback flow,
// which keeps the legacy /auth/powens/* path due to the Powens sandbox
// dashboard accepting only a single redirect URI (cf ADR-020 exception).
const BACKEND_BASE = API_URL.replace(/\/api$/, "");

/* ── Types (mirror backend Pydantic models) ─────────────────────────── */

export interface AssetMetrics {
  ticker: string;
  label: string | null; // fund name as the provider labels it
  price: number;
  weight: number;
  value: number;
  pnl: number;
  pnl_pct: number;
  annual_return: number;
  annual_vol: number;
  sharpe: number;
  drawdown_estimate: number; // theoretical −2σ (normal law)
  max_drawdown_observed: number; // worst peak-to-trough drop observed
  /** What the instrument is, resolved from its official name (ADR-024). */
  asset_class: string;
  index_label: string | null; // index it tracks, e.g. "Actions monde"
  kind: string; // "fund" | "stock" | "unknown"
  is_diversified: boolean; // a fund, and on a broad index
}

export interface PortfolioMetrics {
  total_value: number;
  total_cost: number;
  total_pnl: number;
  total_pnl_pct: number;
  expected_return: number;
  volatility: number;
  sharpe: number;
  drawdown_estimate: number;
  max_drawdown_observed: number;
  /** Days of price history common to every line (a recent fund truncates the basket). */
  history_days: number;
  /** Worst twelve months ever seen on the dominant asset class, and its label. */
  worst_year_class: number | null;
  worst_year_label: string | null;
  /** Lines the stress tests replay with world-equity amplitude, though they are not. */
  replayed_as_world: string[];
  /** Classes whose crisis figures are measured on their own daily index. */
  measured_on_index: string[];
  assets: AssetMetrics[];
  correlation: Record<string, Record<string, number>>;
  /** Tickers with no long-term return assumption: their μ is historical only. */
  unmapped_tickers: string[];
}

export interface StressTestResult {
  id: string;
  label: string;
  description: string;
  start: string;
  end: string;
  /** Share of the whole patrimony the episode would have cost. */
  pnl_pct: number;
  /** Same thing in euros, negative for a loss. */
  loss_eur: number;
  /** What the euro/dollar move added to world equities during the episode;
   *  null when the published euro and dollar figures are not comparable. */
  currency_effect_pct: number | null;
  currency_effect_eur: number | null;
}

export interface DashboardResponse {
  as_of: string;
  metrics: PortfolioMetrics;
  stress_tests: StressTestResult[];
}

export interface TimeseriesResponse {
  dates: string[];
  portfolio: number[];
  benchmark: number[] | null;
  benchmark_ticker: string | null;
  drawdown: number[];
  rolling_sharpe: (number | null)[];
  rolling_window_days: number;
  /** This curve applies today's weights to the past: a backtest of the current
   *  allocation, not the account's history (GIPS 2020). The real one is the
   *  TWR of the « performance » verdict. */
  is_backtest?: boolean;
}

export interface ProjectionBands {
  p10: number[];
  p25: number[];
  p50: number[];
  p75: number[];
  p90: number[];
}

export interface ProjectionResponse {
  months: number[];
  invested: number[];
  bands: ProjectionBands;
  annual_return: number;
  annual_vol: number;
  goal: number | null;
  goal_prob_at_end: number | null;
  goal_prob_by_month: number[] | null;
  // Broker fee impact
  broker_id: string;
  broker: string;
  gross_p50: number[]; // P50 without fees, for comparison
  cumulative_fees: number[]; // €, per-month cumulative
  multi_broker_warning?: string | null;
  weighted_ter?: number; // ADR-021: weighted average TER, ratio (0.0025 = 0.25%/an)
  /** Every amount above is in today's euros, deflated at this annual rate. */
  inflation: number;
  /** Contribution reaching the goal with `target_probability` (inverse problem). */
  required_monthly: number | null;
  target_probability: number | null;
  /** Tax due on the gains at exit, weighted by the user's wrappers. */
  tax_on_gains_pct: number;
  median_after_tax: number | null;
}

export interface BrokerInfo {
  id: string;
  name: string;
}

export interface BrokersResponse {
  default: string;
  brokers: BrokerInfo[];
}

export interface EnvelopeEligibility {
  id: string;
  name: string;
  rate_pct: number;
  ceiling_eur: number | null;
  tax_status: string;
  liquidity_days: number;
  eligible: boolean;
  note: string;
}

export interface EligibleEnvelopesResponse {
  envelopes: EnvelopeEligibility[];
}

export interface EligibilityRequest {
  age: number;
  rfr: number;
  fiscal_shares: number;
}

/** Structured error from the backend's AppError handler. */
export class ApiError extends Error {
  constructor(
    public status: number,
    public type: string,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/** « Max Sharpe » was removed (étude §8.3): with a livret in the universe it
 *  saturates the zero-volatility asset and calls the result optimal. */
export type OptimizerObjective = "min_variance" | "target_volatility" | "from_strategy";

export interface PortfolioPoint {
  weights: number[];
  expected_return: number;
  volatility: number;
  sharpe: number;
}

export interface RebalanceAction {
  ticker: string;
  current_weight: number;
  optimal_weight: number;
  delta_weight: number;
  delta_value: number;
}

export interface RiskContribution {
  tickers: string[];
  fraction: number[];
}

export interface FrontierCurve {
  vol: number[];
  ret: number[];
  sharpe: number[];
  unavailable_reason?: string | null;
}

export interface EnvelopePoint {
  label: string;
  expected_return: number;
  volatility: number;
}

export interface CeilingsUsedDTO {
  livret_a: number;
  livret_a_jeune: number;
  ldds: number;
  lep: number;
  pel: number;
}

export interface OptimizerRequest {
  objective: OptimizerObjective;
  max_volatility?: number;
  target_return?: number;
  include_envelopes?: boolean;
  age?: number;
  rfr?: number;
  fiscal_shares?: number;
  ceilings_used?: CeilingsUsedDTO;
  total_capital?: number;
}

export interface OptimizerResponse {
  objective: OptimizerObjective;
  asset_ids: string[];
  asset_kinds: ("etf" | "envelope")[];
  asset_labels: string[];
  total_capital: number;
  current: PortfolioPoint;
  optimal: PortfolioPoint;
  actions: RebalanceAction[];
  risk_contributions_current: RiskContribution;
  risk_contributions_optimal: RiskContribution;
  frontier_curve: FrontierCurve;
  envelope_points: EnvelopePoint[];
  unmapped_tickers: string[];
}

/* ── Auth types ─────────────────────────────────────────────────────── */

export interface UserRead {
  has_password?: boolean;
  terms_version_accepted: string | null;
  terms_accepted_at: string | null;
  id: string;
  email: string;
  is_active: boolean;
  is_superuser: boolean;
  is_verified: boolean;
  display_name: string | null;
}

export interface UserCreate {
  email: string;
  password: string;
  display_name?: string;
}

export interface LoginRequest {
  email: string;
  password: string;
}

/* ── HTTP client ────────────────────────────────────────────────────── */

export async function http<T>(path: string, init?: RequestInit): Promise<T> {
  // Defaults first, then whatever the caller passed (a Content-Type override
  // for form bodies, an Accept for SSE…) wins. Accept-Language tells the
  // backend which language to answer in (error messages, emails).
  const headers = new Headers({
    "Content-Type": "application/json",
    "Accept-Language": getLocale(),
  });
  new Headers(init?.headers).forEach((value, name) => headers.set(name, value));
  const res = await fetch(`${API_URL}${path}`, {
    credentials: "include", // CRITICAL: send/receive auth cookies cross-origin
    ...init,
    headers,
  });
  if (!res.ok) {
    // Backend errors return {detail, type}; surface both for typed handling upstream.
    let detail = `${res.status} ${res.statusText}`;
    let type = "HttpError";
    try {
      const body = await res.json();
      if (body && typeof body === "object") {
        if (typeof body.detail === "string") detail = body.detail;
        if (typeof body.type === "string") type = body.type;
      }
    } catch {
      /* response wasn't JSON; keep status text */
    }
    throw new ApiError(res.status, type, detail);
  }
  // Some endpoints return 204 No Content (login, logout) — no body to parse
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

/* ── Auth hooks ─────────────────────────────────────────────────────── */

/**
 * Current logged-in user. Returns null when unauthenticated (401), throws otherwise.
 * Used by App.tsx as the route guard signal.
 */
export function useCurrentUser() {
  return useQuery({
    queryKey: ["user", "me"],
    queryFn: async (): Promise<UserRead | null> => {
      try {
        return await http<UserRead>("/users/me");
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) return null;
        throw err;
      }
    },
    staleTime: 5 * 60 * 1000, // 5 min — refetch on focus by default
    retry: false, // never retry auth check
  });
}

export function useLogin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (req: LoginRequest) => {
      // FastAPI-Users expects OAuth2 password flow: form-encoded, field name "username".
      const body = new URLSearchParams({
        username: req.email,
        password: req.password,
      });
      const res = await fetch(`${API_URL}/auth/login`, {
        method: "POST",
        credentials: "include",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "Accept-Language": getLocale(),
        },
        body,
      });
      if (!res.ok) {
        let detail = "Invalid credentials";
        try {
          const j = await res.json();
          if (typeof j?.detail === "string") detail = j.detail;
        } catch {
          /* keep default */
        }
        throw new ApiError(res.status, "LoginFailed", detail);
      }
      // 204 No Content — cookie set by backend
      return true;
    },
    onSuccess: async () => {
      // Clean up past data but keep the user query intact
      qc.removeQueries({ predicate: (query) => query.queryKey[0] !== "user" });
      // Trigger a fresh user fetch (will re-render App and the dashboard)
      await qc.invalidateQueries({ queryKey: ["user", "me"] });
    },
  });
}

export function useRegister() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (req: UserCreate) =>
      http<UserRead>("/auth/register", {
        method: "POST",
        body: JSON.stringify(req),
      }),
    onSuccess: () => {
      // Register doesn't auto-login — caller must call useLogin() next.
      qc.invalidateQueries({ queryKey: ["user", "me"] });
    },
  });
}

export function useLogout() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => http<void>("/auth/logout", { method: "POST" }),
    onSuccess: () => {
      // Immediate UI update: signal the user is no longer authenticated.
      // App.tsx watches ["user", "me"] === null and switches to AuthScreen.
      qc.setQueryData(["user", "me"], null);
      // Then wipe other cached data so next user doesn't see previous content.
      qc.removeQueries({ predicate: (q) => !(q.queryKey[0] === "user" && q.queryKey[1] === "me") });
      clearProfile();
      void clearWidgetSnapshot();
      void disablePush();
      // Legacy: the expert knobs (CMA shrinkage, σ estimator, risk-free) went
      // with the Scanner (§8.3); drop what a previous version stored.
      try {
        window.localStorage.removeItem("tangent.settings");
      } catch {
        /* private mode: nothing stored, nothing to clear */
      }
    },
  });
}

/* ── Query hooks ────────────────────────────────────────────────────── */

/** One position of the profile's « prudent ↔ dynamique » slider (config/risk_levels.yaml). */
export interface RiskLevel {
  level: number;
  label: string;
  target_annual_return: number; // fraction
  max_annual_volatility: number; // fraction
}

export function useRiskLevels() {
  return useQuery({
    queryKey: ["profile", "risk-levels"],
    queryFn: () => http<RiskLevel[]>("/profile/risk-levels"),
    staleTime: Infinity,
  });
}

/** Patrimony snapshot from the DB only (no market data): the one
 *  "patrimoine net" of the app, read by Aperçu and Comptes alike. */
export function useWealthSummary() {
  return useQuery({
    queryKey: ["wealth"],
    queryFn: () => http<WealthSummary>("/wealth"),
    staleTime: 60_000,
  });
}

/** Market-data analytics: seconds to build, and daily closes do not move within a session. */
const ANALYTICS_STALE_MS = 30 * 60_000;

/** Query keys that depend on the user's positions: invalidated after a bank sync. */
const ANALYTICS_KEYS = ["dashboard", "timeseries", "projection", "optimizer", "verdicts"];

function invalidateAnalytics(qc: ReturnType<typeof useQueryClient>) {
  for (const key of ANALYTICS_KEYS) qc.invalidateQueries({ queryKey: [key] });
}

/** Portfolio analytics on the user's positions. */
export function useDashboard() {
  return useQuery({
    queryKey: ["dashboard"],
    queryFn: () => http<DashboardResponse>("/dashboard"),
    staleTime: ANALYTICS_STALE_MS,
  });
}

export function useTimeseries() {
  return useQuery({
    queryKey: ["timeseries"],
    queryFn: () => http<TimeseriesResponse>("/timeseries"),
    staleTime: ANALYTICS_STALE_MS,
  });
}

export function useProjection(
  monthly: number,
  years: number,
  goal?: number,
  brokerId?: string,
  options: { enabled?: boolean } = {},
) {
  return useQuery({
    queryKey: ["projection", monthly, years, goal ?? null, brokerId ?? null],
    queryFn: () => {
      const params = new URLSearchParams({ monthly: String(monthly), years: String(years) });
      if (goal !== undefined && goal > 0) params.set("goal", String(goal));
      if (brokerId) params.set("broker", brokerId);
      return http<ProjectionResponse>(`/projection?${params.toString()}`);
    },
    enabled: (options.enabled ?? true) && monthly >= 0 && years > 0,
    staleTime: ANALYTICS_STALE_MS,
  });
}

export function useBrokers() {
  return useQuery({
    queryKey: ["brokers"],
    queryFn: () => http<BrokersResponse>("/brokers"),
    staleTime: Infinity, // config rarely changes during a session
  });
}

export function useOptimizer(req: OptimizerRequest) {
  return useQuery({
    queryKey: ["optimizer", req],
    queryFn: () =>
      http<OptimizerResponse>("/optimizer", {
        method: "POST",
        body: JSON.stringify(req),
      }),
    enabled:
      req.objective !== "target_volatility" ||
      (req.max_volatility !== undefined && req.max_volatility >= 0),
    staleTime: ANALYTICS_STALE_MS,
  });
}

export function useEligibleEnvelopes(req: EligibilityRequest | null) {
  return useQuery({
    queryKey: ["envelopes", "eligible", req],
    queryFn: () =>
      http<EligibleEnvelopesResponse>("/envelopes/eligible", {
        method: "POST",
        body: JSON.stringify(req),
      }),
    enabled: req !== null,
    staleTime: 5 * 60 * 1000,
  });
}

/* ── Powens sync ─────────────────────────────────────────────────────── */

export interface SyncStatus {
  configured: boolean;
  user_connected: boolean;
  last_sync: string | null;
  last_webhook: string | null;
  last_error: string | null;
  age_hours: number | null;
  positions_count: number;
  cash_balance: number;
  is_stale: boolean;
}

/** Reads the last Powens sync state for the current user. Polled every 30s. */
export function useSyncStatus() {
  return useQuery({
    queryKey: ["sync", "status"],
    queryFn: () => http<SyncStatus>("/sync/status"),
    refetchInterval: 30 * 1000,
    retry: false, // 403 for non-superusers - don't spam retries
  });
}

export function getPowensWebviewUrl(platform: "web" | "app" = "web"): Promise<string> {
  return powensWebviewUrl(`/auth/powens/initiate?platform=${platform}`);
}

/** The Powens page that repairs a connection in error, in place (new password, fresh SCA). */
export function getPowensReconnectUrl(
  connectionId: number,
  platform: "web" | "app" = "web",
): Promise<string> {
  return powensWebviewUrl(
    `/auth/powens/reconnect?connection_id=${connectionId}&platform=${platform}`,
  );
}

async function powensWebviewUrl(path: string): Promise<string> {
  // Powens routes are on /auth/powens/* (ADR-020 Powens exception, not /api/*)
  const powensRes = await fetch(`${BACKEND_BASE}${path}`, {
    credentials: "include",
    headers: { "Accept-Language": getLocale() },
  });
  if (!powensRes.ok) {
    let detail = "Powens initiation failed";
    try {
      const data = (await powensRes.json()) as { detail?: string };
      if (data.detail) detail = data.detail;
    } catch {
      // body not JSON, keep default
    }
    throw new ApiError(powensRes.status, "powens_initiate_failed", detail);
  }
  const result = (await powensRes.json()) as { webview_url: string };
  return result.webview_url;
}

/* ── Enable Banking (ADR-032) ───────────────────────────────────────── */

export interface EnableBankingSession {
  id: string;
  bank_name: string;
  accounts_count: number;
  valid_until: string;
  expired: boolean;
  last_sync_at: string | null;
  last_error: string | null;
}

/** Whether the server holds Enable Banking credentials. */
export function useEnableBankingStatus() {
  return useQuery({
    queryKey: ["enablebanking", "status"],
    queryFn: () => http<{ configured: boolean }>("/enablebanking/status"),
    staleTime: Infinity,
    retry: false,
  });
}

export function useEnableBankingSessions() {
  return useQuery({
    queryKey: ["enablebanking", "sessions"],
    queryFn: () => http<EnableBankingSession[]>("/enablebanking/sessions"),
  });
}

/** Where to send the user so the bank asks for their consent. */
export async function startEnableBankingAuth(
  bankName: string,
  country = "FR",
  platform: "web" | "app" = "web",
): Promise<string> {
  const out = await http<{ url: string }>("/enablebanking/authorize", {
    method: "POST",
    body: JSON.stringify({ bank_name: bankName, country, platform }),
  });
  return out.url;
}

export async function unlinkEnableBankingSession(id: string): Promise<void> {
  await http<void>(`/enablebanking/sessions/${id}`, { method: "DELETE" });
}

/* ── Finverse (ADR-037) ─────────────────────────────────────────────── */

export interface FinverseConnection {
  id: string;
  institution_name: string;
  accounts_count: number;
  last_sync_at: string | null;
  last_error: string | null;
}

/** Whether the server holds Finverse credentials. */
export function useFinverseStatus() {
  return useQuery({
    queryKey: ["finverse", "status"],
    queryFn: () => http<{ configured: boolean }>("/finverse/status"),
    staleTime: Infinity,
    retry: false,
  });
}

export function useFinverseConnections() {
  return useQuery({
    queryKey: ["finverse", "connections"],
    queryFn: () => http<FinverseConnection[]>("/finverse/connections"),
  });
}

/** Where Finverse Link opens: the person picks their bank there. */
export async function startFinverseLink(platform: "web" | "app" = "web"): Promise<string> {
  const out = await http<{ url: string }>("/finverse/link", {
    method: "POST",
    body: JSON.stringify({ platform }),
  });
  return out.url;
}

export async function unlinkFinverseConnection(id: string): Promise<void> {
  await http<void>(`/finverse/connections/${id}`, { method: "DELETE" });
}

/* ── Admin ──────────────────────────────────────────────────────────── */

export interface CategorizeReport {
  learned: number;
  batch: { id: string; n_requests: number } | null;
}

/** Superuser only: past decisions applied at once, the rest sent to the LLM. */
export async function adminCategorizeNow(): Promise<CategorizeReport> {
  return http<CategorizeReport>("/admin/categorize", { method: "POST" });
}

/* ── Password reset hooks ─────────────────────────────────────────────── */
export function useRequestReset() {
  return useMutation({
    mutationFn: (email: string) =>
      http<void>("/auth/password-reset/request", {
        method: "POST",
        body: JSON.stringify({ email }),
      }),
  });
}

export function useVerifyResetCode() {
  return useMutation({
    mutationFn: ({ email, code }: { email: string; code: string }) =>
      http<{ reset_token: string }>("/auth/password-reset/verify", {
        method: "POST",
        body: JSON.stringify({ email, code }),
      }),
  });
}

export function useConfirmReset() {
  return useMutation({
    mutationFn: ({ reset_token, new_password }: { reset_token: string; new_password: string }) =>
      http<void>("/auth/password-reset/confirm", {
        method: "POST",
        body: JSON.stringify({ reset_token, new_password }),
      }),
  });
}

/* ── Bank Accounts (multi-account aggregation, ADR-013 hot+JSONB) ─────────── */

export type BankAccountType =
  // Cash-flow
  | "checking"
  | "savings"
  | "card"
  // Livrets / regulated savings
  | "livret_a"
  | "livret_b"
  | "ldds"
  | "lep"
  | "pel"
  | "cel"
  | "csl"
  | "cat"
  | "deposit"
  // Investment
  | "pea"
  | "cto"
  | "life_insurance"
  | "capitalisation"
  | "real_estate"
  | "crowdlending"
  // Retirement
  | "per"
  | "perp"
  | "perco"
  | "madelin"
  | "article_83"
  // Employee savings
  | "pee"
  | "rsp"
  // Loans
  | "loan"
  | "mortgage"
  | "consumer_credit"
  | "revolving_credit"
  // Misc
  | "joint"
  | "crypto"
  | "other";

export interface LoanResponse {
  total_amount: number | null;
  available_amount: number | null;
  used_amount: number | null;
  subscription_date: string | null;
  maturity_date: string | null;
  start_repayment_date: string | null;
  deferred: boolean | null;
  next_payment_amount: number | null;
  next_payment_date: string | null;
  last_payment_amount: number | null;
  last_payment_date: string | null;
  nb_payments_done: number | null;
  nb_payments_left: number | null;
  nb_payments_total: number | null;
  rate: number | null;
  duration_months: number | null;
  insurance_label: string | null;
  insurance_amount: number | null;
  insurance_rate: number | null;
  account_label: string | null;
  loan_type: string | null;
}

export interface BankAccountResponse {
  id: string;
  provider: string;
  provider_account_id: string;

  // Identification
  name: string;
  type: BankAccountType;
  currency: string;
  institution_name: string | null;

  // Identifiers
  iban: string | null;
  bic: string | null;
  number: string | null;

  // Balance & valuation
  balance: number;
  valuation: number | null;
  coming: number | null;
  coming_balance: number | null;

  // Gain/loss (Powens-computed for invest accounts)
  diff: number | null;
  diff_percent: number | null;
  prev_diff: number | null;
  prev_diff_percent: number | null;

  // Context
  usage: string | null;
  ownership: string | null;
  company_name: string | null;
  opening_date: string | null;

  // State
  bookmarked: boolean;
  display: boolean;

  // Sync tracking
  last_synced_at: string | null;

  // Loan sub-object (only when type is loan-like)
  loan: LoanResponse | null;

  /** Times the amounts above, in euros (ADR-038); null when the ECB has no rate. */
  to_eur?: number | null;
}

export interface HoldingResponse {
  id: string;
  bank_account_id: string;
  provider_investment_id: string;
  ticker: string;
  isin: string | null;
  label: string;
  quantity: number;
  unit_price: number;
  current_value: number;
  currency: string;
  // ADR-021 gap-fill tracking
  ter: number | null;
  ter_source: "api" | "llm" | "user" | null;
  ter_resolved_at: string | null;
  isin_source: "api" | "llm" | "user" | null;
  isin_resolved_at: string | null;
}

export interface BankTransactionResponse {
  id: string;
  bank_account_id: string;
  provider_transaction_id: string;
  amount: number;
  currency: string;
  transaction_date: string;
  description: string;
  category: string | null;
}

/**
 * A transaction enriched with its bank account name + type — what the
 * Dashboard 'Mouvements récents' tile needs to show context like
 * "Carrefour · BoursoBank Compte courant".
 */
export interface RecentTransactionResponse extends BankTransactionResponse {
  bank_account_name: string;
  bank_account_type: string;
}

export interface SyncReport {
  success: boolean;
  accounts_persisted: number;
  holdings_persisted: number;
  transactions_persisted: number;
  legacy_positions_synced?: number;
  error: string | null;
  synced_at: string;
  from_cache?: boolean;
}

export function useBankAccounts() {
  return useQuery({
    queryKey: ["bank-accounts"],
    queryFn: () => http<BankAccountResponse[]>("/accounts"),
    staleTime: 60_000,
  });
}

export function useAccountHoldings(accountId: string | null) {
  return useQuery({
    queryKey: ["bank-accounts", accountId, "holdings"],
    queryFn: () => http<HoldingResponse[]>(`/accounts/${accountId}/holdings`),
    enabled: !!accountId,
  });
}

export function useAccountTransactions(accountId: string | null, limit = 50) {
  return useQuery({
    queryKey: ["bank-accounts", accountId, "transactions", limit],
    queryFn: () =>
      http<BankTransactionResponse[]>(`/accounts/${accountId}/transactions?limit=${limit}`),
    enabled: !!accountId,
  });
}

/**
 * Latest N transactions across ALL bank accounts of the current user.
 * Powers the Dashboard 'Mouvements récents' tile (limit defaults to 5).
 */
export function useRecentTransactions(limit = 5) {
  return useQuery({
    queryKey: ["transactions", "recent", limit],
    queryFn: () =>
      http<RecentTransactionResponse[]>(`/accounts/transactions/recent?limit=${limit}`),
    staleTime: 60_000,
  });
}

export function useSyncBankAccounts() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => http<SyncReport>("/accounts/sync", { method: "POST" }),
    onSuccess: (result) => {
      if (result.success) {
        qc.invalidateQueries({ queryKey: ["bank-accounts"] });
        qc.invalidateQueries({ queryKey: ["wealth"] });
        invalidateAnalytics(qc);
      }
    },
  });
}

export function useRefreshBankAccounts() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => http<SyncReport>("/accounts/refresh", { method: "POST" }),
    onSuccess: (result) => {
      if (result.success) {
        qc.invalidateQueries({ queryKey: ["bank-accounts"] });
        qc.invalidateQueries({ queryKey: ["wealth"] });
        invalidateAnalytics(qc);
      }
    },
  });
}
/* ────────────────────────────────────────────────────────────────────── */
/*  OAuth (Google, cf ADR-014)                                            */
/* ────────────────────────────────────────────────────────────────────── */

export interface OAuthAuthorizeResponse {
  authorization_url: string;
}

export interface OAuthAccountPublic {
  id: string;
  oauth_name: "google" | "apple";
  account_email: string;
}

/** The iPhone app got an Apple id_token from iOS itself: the backend opens the session (ADR-035). */
export function signInWithAppleToken(identityToken: string, nonce: string): Promise<void> {
  return http<void>("/auth/apple/native", {
    method: "POST",
    body: JSON.stringify({ identity_token: identityToken, nonce }),
  });
}

/** The iPhone app trades the code the system browser brought back for the session (ADR-035). */
export function exchangeAppCode(code: string, verifier: string): Promise<void> {
  return http<void>("/auth/exchange", {
    method: "POST",
    body: JSON.stringify({ code, verifier }),
  });
}

/** Which sign-in providers the backend can honour (buttons show only for those). */
export interface AuthProviders {
  google: boolean;
  apple: boolean;
}

export function useAuthProviders() {
  return useQuery({
    queryKey: ["auth", "providers"],
    queryFn: () => http<AuthProviders>("/auth/providers"),
    staleTime: 60 * 60 * 1000,
    // Until the answer arrives, offer what the site has always offered.
    placeholderData: { google: true, apple: false },
  });
}

/**
 * Sign in with Apple, on the site (ADR-035): Apple answers by a POST to the
 * backend, which opens the session and redirects to /?oauth=success.
 */
export async function startAppleLogin(): Promise<void> {
  const res = await fetch(`${API_URL}/auth/apple/authorize`, {
    credentials: "include",
    headers: { "Accept-Language": getLocale() },
  });
  if (!res.ok) {
    throw new ApiError(res.status, "OAuthStartFailed", t("system.api.appleStartFailed"));
  }
  const data = (await res.json()) as OAuthAuthorizeResponse;
  window.location.href = data.authorization_url;
}

/**
 * Initiates Google OAuth login/signup flow.
 * Fetches the Google authorization URL, then navigates the browser to it.
 * Google redirects back to backend's /auth/google/callback after consent;
 * backend sets the auth cookie and redirects to /?oauth=success.
 */
export async function startGoogleLogin(): Promise<void> {
  const res = await fetch(`${API_URL}/auth/google/authorize`, {
    credentials: "include",
    headers: { "Accept-Language": getLocale() },
  });
  if (!res.ok) {
    throw new ApiError(res.status, "OAuthStartFailed", t("system.api.googleStartFailed"));
  }
  const data = (await res.json()) as OAuthAuthorizeResponse;
  window.location.href = data.authorization_url;
}

/**
 * Initiates Google OAuth account linking (user must already be logged in).
 */
export async function startGoogleAssociate(): Promise<void> {
  const res = await fetch(`${API_URL}/auth/associate/google/authorize`, {
    credentials: "include",
    headers: { "Accept-Language": getLocale() },
  });
  if (!res.ok) {
    throw new ApiError(res.status, "OAuthAssociateFailed", t("system.api.googleLinkFailed"));
  }
  const data = (await res.json()) as OAuthAuthorizeResponse;
  window.location.href = data.authorization_url;
}

/** List OAuth accounts linked to the current user. */
export function listOAuthAccounts(): Promise<OAuthAccountPublic[]> {
  return http<OAuthAccountPublic[]>("/users/me/oauth-accounts");
}

/** Unlink an OAuth account by id. */
export function deleteOAuthAccount(id: string): Promise<void> {
  return http<void>(`/users/me/oauth-accounts/${encodeURIComponent(id)}`, { method: "DELETE" });
}

/* ────────────────────────────────────────────────────────────────────── */
/*  Claude connector (ADR-040)                                            */
/* ────────────────────────────────────────────────────────────────────── */

export interface ConnectorConnection {
  id: string;
  client_name: string;
  created_at: string;
  last_used_at: string | null;
}

export interface ConnectorInfo {
  /** The address to paste into Claude. */
  url: string;
  connections: ConnectorConnection[];
}

export interface ConnectRequest {
  /** What the client calls itself: a claim, not a proof. */
  client_name: string;
  /** Where the answer goes, checked by the backend. */
  returns_to: string;
}

export function fetchConnector(): Promise<ConnectorInfo> {
  return http<ConnectorInfo>("/connector");
}

export function disconnectConnector(id: string): Promise<void> {
  return http<void>(`/connector/connections/${encodeURIComponent(id)}`, { method: "DELETE" });
}

export function readConnectRequest(request: string): Promise<ConnectRequest> {
  return http<ConnectRequest>("/connector/request", {
    method: "POST",
    body: JSON.stringify({ request }),
  });
}

/** Say yes or no to Claude; the browser then follows `redirect_url`. */
export function decideConnectRequest(
  request: string,
  approve: boolean,
): Promise<{ redirect_url: string }> {
  return http<{ redirect_url: string }>("/connector/decision", {
    method: "POST",
    body: JSON.stringify({ request, approve }),
  });
}

/* ────────────────────────────────────────────────────────────────────── */
/*  Terms acceptance (CGU + Privacy click-through)                        */
/* ────────────────────────────────────────────────────────────────────── */

export interface TermsVersion {
  version: string;
}

export interface TermsStatus {
  version: string;
  accepted_at: string;
}

/** Public endpoint — no auth required. */
export function fetchTermsVersion(): Promise<TermsVersion> {
  return http<TermsVersion>("/auth/terms-version");
}

/** User accepts the current Terms + Privacy version. */
export function acceptTerms(version: string): Promise<TermsStatus> {
  return http<TermsStatus>("/users/me/accept-terms", {
    method: "POST",
    body: JSON.stringify({ version }),
  });
}

/* ────────────────────────────────────────────────────────────────────── */
/*  Account management                                                    */
/* ────────────────────────────────────────────────────────────────────── */

export interface BankConnection {
  connection_id: number;
  institution_name: string;
  accounts_count: number;
  last_update: string | null;
  error: string | null;
}

export async function changePassword(
  current_password: string,
  new_password: string,
): Promise<void> {
  await http<void>("/users/me/change-password", {
    method: "POST",
    body: JSON.stringify({ current_password, new_password }),
  });
}

/* ── Picks ──────────────────────────────────────────────────────────── */

export interface PicksYear {
  year: number;
  strategy: number;
  universe: number;
}

export interface PicksResponse {
  computed_at: string;
  as_of: string;
  next_review: string;
  review: "monthly" | "quarterly" | "annual";
  guard_on: boolean;
  held: string[];
  bought: string[];
  sold: string[];
  universe_size: number;
  indices: string[];
  top: number;
  track_record: {
    since: string;
    cagr: number;
    universe_cagr: number;
    max_drawdown: number;
    universe_max_drawdown: number;
    turnover: number;
    reviews: number;
    guarded_reviews: number;
    yearly: PicksYear[];
  };
}

/**
 * Today's momentum list and its track record, as the server last computed it.
 * 503 for the few minutes after a restart while it is being computed: the
 * query then asks again every minute until the list is there.
 */
export function usePicks() {
  return useQuery({
    queryKey: ["picks"],
    queryFn: () => http<PicksResponse>("/picks"),
    staleTime: 60 * 60_000,
    retry: false,
    refetchInterval: (query) => (query.state.data ? false : 60_000),
  });
}

/* ── Briefing on demand (admin, debug) ──────────────────────────────── */

/**
 * Generate today's briefing now instead of tonight. The route streams the
 * text as server-sent events; the stream is read to the end and the
 * briefing is then in `/reviews/today`. Rejected before the stream starts
 * with the usual statuses (403 not an admin, 409 already generated, 503
 * budget reached) and mid-stream with an `error` event.
 */
export async function generateReviewNow(): Promise<void> {
  const res = await fetch(`${API_URL}/reviews/generate`, {
    method: "POST",
    credentials: "include",
    headers: { Accept: "text/event-stream", "Accept-Language": getLocale() },
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = (await res.json()) as { detail?: string };
      if (body.detail) detail = body.detail;
    } catch {
      // not JSON: keep the status line
    }
    throw new ApiError(res.status, "HttpError", detail);
  }
  const text = await res.text();
  const failed = text.match(/^event: error\ndata: (.*)$/m);
  if (failed) {
    let reason = "internal";
    try {
      reason = (JSON.parse(failed[1]) as { reason?: string }).reason ?? reason;
    } catch {
      // keep "internal"
    }
    throw new ApiError(500, "ReviewError", t("system.api.reviewFailed", { reason }));
  }
}

/* ── Market leads (ADR-033) ─────────────────────────────────────────── */

export type MarketLeadSource =
  "polymarket" | "kalshi" | "edgar_form4" | "edgar_13f" | "edgar_13d" | "cftc";

export interface MarketLead {
  source: MarketLeadSource;
  kind: string; // prediction_move | prediction_state | insider_cluster | insider_buy | fund_*
  title: string;
  detail: string;
  url: string;
  observed_at: string; // YYYY-MM-DD
  symbols: string[];
  weight: number; // crude order only
}

export interface MarketLeadsResponse {
  computed_at: string; // ISO-8601, UTC
  leads: MarketLead[];
}

/** What the night collected, raw. 503 until the first collection: polled every minute then. */
export function useMarketLeads() {
  return useQuery({
    queryKey: ["market-leads"],
    queryFn: () => http<MarketLeadsResponse>("/market-leads"),
    staleTime: 60 * 60_000,
    retry: false,
    refetchInterval: (query) => (query.state.data ? false : 60_000),
  });
}

/* ── Quotes: one line's own price ───────────────────────────────────── */

export type QuoteScale = "1d" | "1w" | "1m" | "6m" | "1y" | "5y" | "max";
/** Shortest first: the order of the buttons, and the direction a pinch walks. */
export const QUOTE_SCALES: readonly QuoteScale[] = ["1d", "1w", "1m", "6m", "1y", "5y", "max"];

export interface QuotePoint {
  t: string; // ISO-8601 with the exchange's offset
  close: number;
}

export interface QuoteHistory {
  symbol: string;
  name: string | null;
  currency: string;
  scale: QuoteScale;
  interval: string; // the bar size served: 5m, 15m, 1h, 1d, 1wk, 1mo
  points: QuotePoint[];
  previous_close: number | null; // the close before the window, for the one-day change
}

export interface QuoteMatch {
  symbol: string;
  name: string;
  exchange: string;
  kind: "equity" | "etf" | "index";
}

/**
 * The closes of one symbol at one scale. `isin` lets the backend fall back
 * on the venue OpenFIGI names when Yahoo does not know the bank's ticker.
 * The previous scale's curve stays on screen while the next one loads.
 */
export function useQuoteHistory(symbol: string | null, scale: QuoteScale, isin?: string | null) {
  const params = new URLSearchParams({ symbol: symbol ?? "", scale });
  if (isin) params.set("isin", isin);
  return useQuery({
    queryKey: ["quotes", "history", symbol, scale, isin ?? null],
    queryFn: () => http<QuoteHistory>(`/quotes/history?${params}`),
    enabled: symbol !== null && symbol !== "",
    staleTime: 5 * 60_000,
    retry: false,
    placeholderData: keepPreviousData,
  });
}

/** Instruments matching a name or symbol; asks nothing under two characters. */
export function useQuoteSearch(query: string) {
  const q = query.trim();
  return useQuery({
    queryKey: ["quotes", "search", q.toLowerCase()],
    queryFn: () => http<QuoteMatch[]>(`/quotes/search?q=${encodeURIComponent(q)}`),
    enabled: q.length >= 2,
    staleTime: 60 * 60_000,
    retry: false,
    placeholderData: keepPreviousData,
  });
}

/** Admin: collect now instead of tonight. Answers at once; the list lands minutes later. */
export async function adminRefreshMarketLeads(): Promise<{ started: boolean }> {
  return http<{ started: boolean }>("/admin/market-leads/refresh", { method: "POST" });
}

/* ── Spending ───────────────────────────────────────────────────────── */

export interface MonthSpending {
  month: string; // "2026-09"
  total: number; // € spent
  income: number; // € received, own transfers left out
  by_category: Record<string, number>;
}

export interface Merchant {
  name: string;
  total: number;
  count: number;
}

export interface CategorySpending {
  category: string;
  total: number;
  share: number;
}

export interface SpendingResponse {
  months: MonthSpending[]; // oldest first, current month last (partial)
  categories: CategorySpending[]; // whole window, largest first
  merchants: Merchant[]; // where the money went most, over the window
  monthly_average: number | null; // spending, complete months only
  monthly_income_average: number | null; // income, complete months only
  current_month_total: number;
  unlabelled_share: number;
}

/** Debits on current accounts, per month and category. */
export function useSpending(months = 6) {
  return useQuery({
    queryKey: ["spending", months],
    queryFn: () => http<SpendingResponse>(`/spending?months=${months}`),
    staleTime: 60_000,
  });
}

/* ── The phone, for the morning briefing's notification (ADR-037) ────── */

/** Tell the backend where to reach this phone. The language comes from the header. */
export async function registerDevice(token: string): Promise<void> {
  await http<void>("/devices", { method: "POST", body: JSON.stringify({ token }) });
}

/** Signing out, or turning the notification off. */
export async function forgetDevice(token: string): Promise<void> {
  await http<void>(`/devices/${token}`, { method: "DELETE" });
}

/** Everything the account holds and computes, as one JSON file (for debugging). */
export async function exportEverything(): Promise<Blob> {
  const res = await fetch(`${API_URL}/export`, {
    credentials: "include",
    headers: { "Accept-Language": getLocale() },
  });
  if (!res.ok) throw new ApiError(res.status, "HttpError", `${res.status} ${res.statusText}`);
  return res.blob();
}

export async function deleteMyAccount(payload: {
  confirmation: string;
  current_password: string | null;
}): Promise<void> {
  await http<void>("/users/me/delete-account", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function fetchBankConnections(): Promise<BankConnection[]> {
  return http<BankConnection[]>("/accounts/connections");
}

export async function unlinkBankConnection(connectionId: number): Promise<void> {
  await http<void>(`/accounts/connections/${connectionId}`, {
    method: "DELETE",
  });
}

/* ────────────────────────────────────────────────────────────────────── */
/*  Wealth summary types (Phase 2)                                        */
/* ────────────────────────────────────────────────────────────────────── */

export interface EnvelopeSummary {
  name: string;
  institution_name: string | null;
  envelope_type: string;
  balance: number;
  display_name: string | null;
  rate_pct: number | null;
  ceiling_eur: number | null;
  headroom_eur: number | null;
}

export interface LoanSummary {
  name: string;
  institution_name: string | null;
  outstanding_balance: number;
  interest_rate_pct: number | null;
  monthly_payment: number | null;
  next_payment_date: string | null;
  deferral_until: string | null;
  is_in_deferral: boolean;
}

export interface WealthSummary {
  net_worth: number;
  total_assets: number;
  total_liabilities: number;
  checking_total: number;
  pea_cash_total: number;
  envelopes_total: number;
  investments_total: number;
  unrealized_pnl: number;
  envelopes: EnvelopeSummary[];
  loans: LoanSummary[];
}

/* ── Portfolio reviews (PR5-6) ─────────────────────────────────────── */

export interface ReviewSource {
  url: string;
  title?: string;
}

export interface PortfolioReviewResponse {
  id: string;
  review_date: string;
  content: string;
  model_used: string;
  input_tokens: number;
  output_tokens: number;
  web_searches_count: number;
  cost_usd: number;
  sources: ReviewSource[];
  created_at: string;
}

/** Past briefings, newest first (GET /reviews). Only fetched when a sheet needs them. */
export function useReviews(enabled: boolean, limit = 30) {
  return useQuery({
    queryKey: ["reviews", "list", limit],
    queryFn: () => http<PortfolioReviewResponse[]>(`/reviews?limit=${limit}`),
    enabled,
    staleTime: 1000 * 60 * 5,
  });
}

export function useTodayReview() {
  return useQuery({
    queryKey: ["reviews", "today"],
    queryFn: () => http<PortfolioReviewResponse | null>("/reviews/today"),
    staleTime: 1000 * 60 * 5, // 5 min
  });
}

// ── ADR-021 Universal Gap-Filler ───────────────────────────────────────────

export interface FieldOverrideResponse {
  field: string;
  value: number | string;
  source: "user";
  resolved_at: string;
}

/** Override the category of a movement (closed taxonomy, cf. lib/accounts.ts). */
export function useUpdateTransactionCategory(accountId: string | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ transactionId, category }: { transactionId: string; category: string }) =>
      http<FieldOverrideResponse>(`/accounts/transactions/${transactionId}/category`, {
        method: "PUT",
        body: JSON.stringify({ category }),
      }),
    onSuccess: () => {
      if (accountId) {
        qc.invalidateQueries({ queryKey: ["bank-accounts", accountId, "transactions"] });
      }
      qc.invalidateQueries({ queryKey: ["transactions", "recent"] });
    },
  });
}

/**
 * Override the TER of a holding. Sets source='user' which beats LLM/API values
 * forever. Auto-invalidates the holdings query so the UI refetches.
 */
export function useUpdateHoldingTer(accountId: string | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ holdingId, ter }: { holdingId: string; ter: number }) =>
      http<FieldOverrideResponse>(`/accounts/holdings/${holdingId}/ter`, {
        method: "PUT",
        body: JSON.stringify({ ter }),
      }),
    onSuccess: () => {
      if (accountId) {
        qc.invalidateQueries({ queryKey: ["bank-accounts", accountId, "holdings"] });
      }
    },
  });
}

// ── Verdicts (ADR-023) ────────────────────────────────────────────────────

export type VerdictStatus = "green" | "amber" | "red" | "unknown";

/** One conclusion of the method: a status, one sentence, euros, an action. */
export interface Verdict {
  id: string;
  title: string;
  status: VerdictStatus;
  headline: string;
  /** What fixing the situation would earn per year; 0 when nothing to fix. */
  impact_eur_per_year: number | null;
  action: string | null;
  /** Free-form breakdown for the Méthode tab; shape depends on `id`. */
  details: Record<string, unknown>;
}

export interface VerdictsResponse {
  computed_at: string;
  verdicts: Verdict[];
}

export interface FeesVerdictLine {
  ticker: string;
  label: string;
  account: string;
  value_eur: number;
  ter: number | null;
  /** Document the TER was read from (KID, factsheet). */
  ter_source_url: string | null;
  fund_fee_eur: number | null;
}

/** `details` of the « répartition » verdict (id "diversification"). */
export interface DiversificationVerdictDetails {
  positions_total_eur?: number;
  single_line_max?: number;
  lines?: {
    label: string;
    value_eur: number;
    weight: number;
    index_label: string | null;
    asset_class: string;
    diversified: boolean;
  }[];
  duplicates?: { index_label: string; labels: string[]; weight: number }[];
  concentrated?: { label: string; weight: number; index_label: string | null; kind: string }[];
  unrecognised?: string[];
}

/** `details` of the « frais réels » verdict (id "fees"). */
export interface FeesVerdictDetails {
  positions_total_eur?: number;
  total_fees_eur?: number;
  total_fees_pct?: number;
  fund_fees_eur?: number;
  broker_fees_eur?: number;
  broker_name?: string;
  /** False when we do not know the user's broker: its fees are not counted. */
  broker_known?: boolean;
  monthly_contribution_eur?: number;
  reference_pct?: number;
  reference_eur?: number;
  coverage?: number;
  lines?: FeesVerdictLine[];
  missing_ter?: { ticker: string; label: string; value_eur: number }[];
  uncovered_accounts?: { name: string; account_type: string; value_eur: number }[];
  thresholds?: { green_max: number; amber_max: number };
}

/** The method's verdicts on the user's patrimony (GET /verdicts). */
export function useVerdicts() {
  return useQuery({
    queryKey: ["verdicts"],
    queryFn: () => http<VerdictsResponse>("/verdicts"),
    staleTime: ANALYTICS_STALE_MS,
  });
}

export interface NextEuroStep {
  id: "precaution" | "lep" | "pea" | "per";
  label: string;
  status: VerdictStatus;
  text: string;
  impact_eur_per_year: number | null;
}

/** `details` of the « où placer le prochain euro » verdict (id "next_euro"). */
export interface NextEuroVerdictDetails {
  destination?: string;
  steps?: NextEuroStep[];
  precaution?: {
    liquid_eur: number;
    monthly_spending_eur: number | null;
    target_eur: number | null;
    months_covered: number | null;
    target_months: number;
  };
  tax?: { tmi: number | null; rfr_eur: number | null; fiscal_shares: number | null };
  per?: { has_per: boolean; ceiling_eur: number | null; gain_eur_per_year: number };
  pea?: { has_pea: boolean; value_eur: number; ceiling_eur: number; gain_eur_per_year: number };
  lep?: { eligible: boolean | null; has_lep: boolean; gain_eur_per_year: number };
  cto_value_eur?: number;
  profile_complete?: boolean;
}

/** `details` of the « part d'actions » verdict (id "risk_share"). */
export interface RiskShareVerdictDetails {
  /** A century of realized returns, so « pourquoi ce risque » has an answer. */
  long_run?: { equities: number; bonds: number; from_year: number; to_year: number };
  actual_share?: number;
  target_share?: number;
  merton_share?: number;
  horizon_cap?: number;
  horizon_years?: number;
  risk_level?: number;
  risk_label?: string;
  gamma?: number | null;
  equity_eur?: number;
  non_equity_eur?: number;
  pocket_eur?: number;
  bad_year_eur?: number;
  band?: number;
  equity_premium?: number;
  equity_sigma?: number;
}

/** `details` of the « taux d'épargne » verdict (id "savings_rate"). */
export interface SavingsRateVerdictDetails {
  income_monthly_eur?: number;
  rfr_eur?: number;
  monthly_dca_eur?: number;
  monthly_saved_observed_eur?: number | null;
  monthly_saved_used_eur?: number;
  source?: "observed" | "declared";
  rate?: number;
  target_rate?: number;
  target_monthly_eur?: number;
  missing_monthly_eur?: number;
  gap_at_horizon_eur?: number;
  horizon_years?: number;
  growth_for_horizon?: number;
  escalation?: number;
  escalated_next_year_eur?: number;
  amber_min?: number;
}

/** `details` of the « épargne pour ton objectif » verdict (id "goal"). */
export interface GoalVerdictDetails {
  goal_eur?: number;
  horizon_years?: number;
  initial_eur?: number;
  monthly_used_eur?: number;
  monthly_source?: "observed" | "declared";
  probability?: number;
  target_probability?: number;
  amber_probability?: number;
  required_monthly_eur?: number;
  extra_monthly_eur?: number;
  p10_eur?: number;
  p50_eur?: number;
  p90_eur?: number;
  equity_share?: number;
  mu_nominal?: number;
  mu_real?: number;
  sigma?: number;
  inflation?: number;
  n_paths?: number;
}

export interface WithdrawalRateResponse {
  withdrawal_rate: number; // fraction, e.g. 0.035
  note: string;
}

/** The app's one sustainable withdrawal rate (config/verdicts.yaml). */
export function useWithdrawalRate() {
  return useQuery({
    queryKey: ["withdrawal-rate"],
    queryFn: () => http<WithdrawalRateResponse>("/withdrawal-rate"),
    staleTime: Infinity,
  });
}

/** `details` of the « ce que tes placements ont vraiment rapporté » verdict. */
export interface PerformanceVerdictDetails {
  start?: string;
  end?: string;
  days?: number;
  min_days?: number;
  twr?: number | null;
  twr_annualized?: number | null;
  irr?: number | null;
  behaviour_gap?: number | null;
  net_flows_eur?: number;
  first_value_eur?: number;
  last_value_eur?: number;
  max_drawdown?: number;
  index?: number[];
}

/** `details` of the « baisse depuis le plus haut » verdict. */
export interface DrawdownVerdictDetails {
  /** 150 years of context: the worst twelve months US equities ever had, in real terms. */
  worst_year_ever?: { return: number; from_year: number; to_year: number };
  drawdown?: number;
  max_drawdown?: number;
  peak_day?: string | null;
  missing_eur?: number;
  alert_step?: number;
  red_at?: number;
  steps_crossed?: number;
  last_value_eur?: number;
}
