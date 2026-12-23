import { useMutation, useQuery } from "@tanstack/react-query";
import { Ban, Eye, Loader2, Pencil } from "lucide-react";

import { decideConnectRequest, readConnectRequest } from "@/api";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useT } from "@/i18n";
import { clearConnectRequest } from "@/lib/connect";

interface ConnectClaudeProps {
  /** The signed request Claude's visit started with. */
  request: string;
  email: string;
  /** Give up on the request and open the app. */
  onLeave: () => void;
}

/** Full-page question: may Claude read this account? (ADR-040) */
export function ConnectClaude({ request, email, onLeave }: ConnectClaudeProps) {
  const { t } = useT();
  const asked = useQuery({
    queryKey: ["connect-request", request],
    queryFn: () => readConnectRequest(request),
    retry: false,
    staleTime: Infinity,
  });
  const decision = useMutation({
    mutationFn: (approve: boolean) => decideConnectRequest(request, approve),
    onSuccess: ({ redirect_url }) => {
      clearConnectRequest();
      window.location.assign(redirect_url);
    },
  });

  const error = asked.error ?? decision.error;
  if (error) {
    return (
      <Page title={t("connect.failedTitle")}>
        <p className="text-sm text-muted-foreground">{error.message}</p>
        <Button className="w-full" onClick={onLeave}>
          {t("connect.backToApp")}
        </Button>
      </Page>
    );
  }
  if (!asked.data) {
    return (
      <Page>
        <p className="text-sm text-muted-foreground">{t("common.loading")}</p>
      </Page>
    );
  }

  const { client_name, returns_to } = asked.data;
  const local = /^(localhost|127\.0\.0\.1|\[::1\])(:|$)/.test(returns_to);
  const answered = decision.isPending || decision.isSuccess;

  return (
    <Page title={t("connect.title", { name: client_name })}>
      <p className="text-sm text-muted-foreground">{t("connect.account", { email })}</p>
      <Rights
        icon={<Eye className="h-4 w-4" />}
        title={t("connect.canRead")}
        items={[t("connect.read1"), t("connect.read2"), t("connect.read3")]}
      />
      <Rights
        icon={<Pencil className="h-4 w-4" />}
        title={t("connect.canWrite")}
        items={[t("connect.write1")]}
      />
      <Rights
        icon={<Ban className="h-4 w-4" />}
        title={t("connect.cannot")}
        items={[t("connect.never1")]}
      />
      <p className="rounded-md border bg-muted/30 p-3 text-sm">
        {t(local ? "connect.warningLocal" : "connect.warning", { host: returns_to })}
      </p>
      <div className="flex flex-col gap-2 sm:flex-row-reverse">
        <Button className="flex-1" onClick={() => decision.mutate(true)} disabled={answered}>
          {answered && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
          {answered ? t("connect.returning") : t("connect.approve")}
        </Button>
        <Button
          variant="outline"
          className="flex-1"
          onClick={() => decision.mutate(false)}
          disabled={answered}
        >
          {t("connect.deny")}
        </Button>
      </div>
    </Page>
  );
}

function Page({ title, children }: { title?: string; children: React.ReactNode }) {
  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4 py-8">
      <Card className="w-full max-w-md">
        {title && (
          <CardHeader>
            <CardTitle className="text-xl">{title}</CardTitle>
          </CardHeader>
        )}
        <CardContent className={title ? "space-y-5" : "pt-6"}>{children}</CardContent>
      </Card>
    </div>
  );
}

function Rights({ icon, title, items }: { icon: React.ReactNode; title: string; items: string[] }) {
  return (
    <div className="flex gap-3">
      <span className="mt-0.5 text-muted-foreground" aria-hidden="true">
        {icon}
      </span>
      <div className="space-y-1 text-sm">
        <p className="font-medium">{title}</p>
        <ul className="space-y-1 text-muted-foreground">
          {items.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      </div>
    </div>
  );
}
