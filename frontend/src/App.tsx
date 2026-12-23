import { useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Navigate, Route, Routes, useLocation, useNavigate } from "react-router-dom";

import { fetchTermsVersion, useCurrentUser } from "@/api";
import { t, useLocale } from "@/i18n";
import { clearConnectRequest, pendingConnectRequest } from "@/lib/connect";
import { useProfileSync } from "@/lib/profile-sync";
import { NativeGate } from "@/native/NativeGate";
import { syncPushOnLaunch } from "@/native/push";
import { listenForAppReturn } from "@/native/session";

import { AppShell } from "@/components/AppShell";
import { NAV_PATHS } from "@/components/Sidebar";

import { AccountTab } from "@/components/AccountTab";
import { Accounts } from "@/components/Accounts";
import { AddBankButton } from "@/components/AddBankButton";
import { AuthScreen } from "@/components/auth/AuthScreen";
import { UserMenu } from "@/components/auth/UserMenu";
import { ConnectClaude } from "@/components/ConnectClaude";
import { Dashboard } from "@/components/Dashboard";
import {
  EnableBankingCallbackHandler,
  FinverseCallbackHandler,
} from "@/components/EnableBankingCallback";
import { Methode } from "@/components/Methode";
import { OAuthCallbackHandler } from "@/components/OAuthCallback";
import { Picks } from "@/components/Picks";
import { MarketLeads } from "@/components/MarketLeads";
import { Placements } from "@/components/Placements";
import { PowensCallbackHandler } from "@/components/PowensCallback";
import { ProfilePage } from "@/components/Profile";
import { Projection } from "@/components/Projection";
import { Quotes } from "@/components/Quotes";
import { Spending } from "@/components/Spending";
import { TermsGate } from "@/components/TermsGate";

export default function App() {
  return (
    <NativeGate>
      <Gate />
    </NativeGate>
  );
}

function Gate() {
  const auth = useCurrentUser();
  const qc = useQueryClient();
  // A language change remounts the tree below: every label, number and date
  // is re-read, including the ones computed outside hooks. The URL keeps the place.
  const locale = useLocale();
  useProfileSync(!!auth.data);
  const navigate = useNavigate();
  // Read on every render: signing in may leave for Google and come back on another URL.
  const connectRequest = pendingConnectRequest(useLocation());

  // The phone: a sign-in finished in the system browser comes back as a tangent:// URL.
  useEffect(() => listenForAppReturn(qc, (e) => window.alert(e.message)), [qc]);

  // Apple can hand out a new address for the same phone: say hello at each launch.
  const signedIn = !!auth.data;
  useEffect(() => {
    if (signedIn) void syncPushOnLaunch();
  }, [signedIn]);

  const termsVersionQuery = useQuery({
    queryKey: ["terms-version"],
    queryFn: fetchTermsVersion,
    enabled: !!auth.data,
    staleTime: Infinity,
  });

  if (auth.isLoading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-background">
        <p className="text-sm text-muted-foreground">{t("common.loading")}</p>
      </div>
    );
  }

  if (!auth.data) {
    return <AuthScreen key={locale} />;
  }

  const currentTermsVersion = termsVersionQuery.data?.version;
  if (currentTermsVersion && auth.data.terms_version_accepted !== currentTermsVersion) {
    return <TermsGate key={locale} user={auth.data} />;
  }

  if (connectRequest) {
    return (
      <ConnectClaude
        key={locale}
        request={connectRequest}
        email={auth.data.email}
        onLeave={() => {
          clearConnectRequest();
          navigate(NAV_PATHS.overview, { replace: true });
        }}
      />
    );
  }

  return <Shell key={locale} />;
}

function Shell() {
  const { pathname } = useLocation();
  const navigate = useNavigate();

  // Title + actions vary per route
  const config = getViewConfig(pathname, {
    headerActions: pathname === NAV_PATHS.accounts ? <AddBankButton /> : null,
  });

  return (
    <>
      <PowensCallbackHandler />
      <EnableBankingCallbackHandler />
      <FinverseCallbackHandler />
      <OAuthCallbackHandler />
      <AppShell
        pageTitle={config.title}
        pageSubtitle={config.subtitle}
        headerActions={config.headerActions}
        sidebarFooter={<UserMenu />}
      >
        <Routes>
          <Route
            path={NAV_PATHS.overview}
            element={<Dashboard onNavigateToAccounts={() => navigate(NAV_PATHS.accounts)} />}
          />
          <Route path={NAV_PATHS.accounts} element={<Accounts />} />
          <Route path={NAV_PATHS.spending} element={<Spending />} />
          <Route path={NAV_PATHS.investments} element={<Placements />} />
          <Route path={NAV_PATHS.quotes} element={<Quotes />} />
          <Route path={NAV_PATHS.picks} element={<Picks />} />
          <Route path={NAV_PATHS.leads} element={<MarketLeads />} />
          <Route path={NAV_PATHS.projection} element={<Projection />} />
          <Route path={NAV_PATHS.method} element={<Methode />} />
          <Route path={NAV_PATHS.profile} element={<ProfilePage />} />
          <Route path={NAV_PATHS.account} element={<AccountView />} />
          <Route path="*" element={<Navigate to={NAV_PATHS.overview} replace />} />
        </Routes>
      </AppShell>
    </>
  );
}

function AccountView() {
  return (
    <div className="mx-auto max-w-4xl space-y-8 pb-24">
      <AccountTab />
    </div>
  );
}

interface ViewConfigInputs {
  headerActions: React.ReactNode;
}

interface ViewConfig {
  title: string;
  subtitle?: React.ReactNode;
  headerActions?: React.ReactNode;
}

function getViewConfig(pathname: string, inputs: ViewConfigInputs): ViewConfig {
  const { headerActions } = inputs;

  switch (pathname) {
    case NAV_PATHS.accounts:
      return { title: t("nav.accounts"), subtitle: t("view.accounts.subtitle"), headerActions };
    case NAV_PATHS.spending:
      return { title: t("nav.spending"), subtitle: t("view.spending.subtitle") };
    case NAV_PATHS.projection:
      return { title: t("nav.projection"), subtitle: t("view.projection.subtitle") };
    case NAV_PATHS.investments:
      return { title: t("nav.investments"), subtitle: t("view.investments.subtitle") };
    case NAV_PATHS.quotes:
      return { title: t("nav.quotes"), subtitle: t("view.quotes.subtitle") };
    case NAV_PATHS.picks:
      return { title: t("nav.picks"), subtitle: t("view.picks.subtitle") };
    case NAV_PATHS.leads:
      return { title: t("nav.leads"), subtitle: t("view.leads.subtitle") };
    case NAV_PATHS.method:
      return { title: t("nav.method"), subtitle: t("view.method.subtitle") };
    case NAV_PATHS.profile:
      return { title: t("nav.profile"), subtitle: t("view.profile.subtitle") };
    case NAV_PATHS.account:
      return { title: t("nav.account"), subtitle: t("view.account.subtitle") };
    default:
      return { title: t("nav.overview"), subtitle: t("view.overview.subtitle") };
  }
}
