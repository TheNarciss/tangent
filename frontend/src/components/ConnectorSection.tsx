import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Copy, Unlink } from "lucide-react";

import { disconnectConnector, fetchConnector, type ConnectorConnection } from "@/api";
import { Button } from "@/components/ui/button";
import { Section } from "@/components/ui/section";
import { LOCALE_TAGS, getLocale, useT } from "@/i18n";

const QUERY_KEY = ["connector"];

function day(iso: string): string {
  return new Date(iso).toLocaleDateString(LOCALE_TAGS[getLocale()], {
    day: "numeric",
    month: "long",
    year: "numeric",
  });
}

/** « Mon compte »: the address to give Claude, and the connections open today (ADR-040). */
export function ConnectorSection() {
  const { t } = useT();
  const connector = useQuery({ queryKey: QUERY_KEY, queryFn: fetchConnector });
  const [copied, setCopied] = useState(false);

  const copy = async (url: string) => {
    try {
      await navigator.clipboard.writeText(url);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      /* clipboard refused: the address stays selectable */
    }
  };

  return (
    <Section title={t("account.connector.title")} description={t("account.connector.desc")}>
      {connector.isLoading && (
        <p className="text-sm text-muted-foreground">{t("common.loading")}</p>
      )}
      {connector.isError && (
        <p className="text-sm text-[hsl(var(--loss))]">{t("account.connector.loadFailed")}</p>
      )}
      {connector.data && (
        <>
          <ol className="list-decimal space-y-2 pl-5 text-sm">
            <li>
              {t("account.connector.step1")}
              <div className="mt-2 flex items-center gap-2 rounded-md border bg-muted/30 py-1 pl-3 pr-1">
                <code className="min-w-0 flex-1 select-all break-all text-xs">
                  {connector.data.url}
                </code>
                <Button
                  variant="ghost"
                  size="sm"
                  className="shrink-0 gap-2"
                  onClick={() => copy(connector.data.url)}
                >
                  {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                  {copied ? t("account.connector.copied") : t("account.connector.copy")}
                </Button>
              </div>
            </li>
            <li>{t("account.connector.step2")}</li>
            <li>{t("account.connector.step3")}</li>
          </ol>
          {connector.data.connections.length > 0 && (
            <div className="space-y-2">
              <h3 className="text-sm font-medium">{t("account.connector.connections")}</h3>
              {connector.data.connections.map((c) => (
                <ConnectionRow key={c.id} connection={c} />
              ))}
            </div>
          )}
        </>
      )}
    </Section>
  );
}

function ConnectionRow({ connection }: { connection: ConnectorConnection }) {
  const { t } = useT();
  const qc = useQueryClient();
  const cut = useMutation({
    mutationFn: () => disconnectConnector(connection.id),
    onSuccess: () => qc.invalidateQueries({ queryKey: QUERY_KEY }),
  });
  const used = connection.last_used_at
    ? t("account.connector.lastUsed", { date: day(connection.last_used_at) })
    : t("account.connector.neverUsed");

  return (
    <div className="rounded-md border px-3 py-2">
      <div className="flex items-center gap-3">
        <div className="min-w-0 flex-1">
          <p className="truncate text-sm font-medium">{connection.client_name}</p>
          <p className="text-xs text-muted-foreground">
            {t("account.connector.since", { date: day(connection.created_at) })}, {used}
          </p>
        </div>
        <Button
          variant="ghost"
          size="sm"
          onClick={() => cut.mutate()}
          disabled={cut.isPending}
          className="gap-2 text-muted-foreground hover:text-[hsl(var(--loss))]"
        >
          <Unlink className="h-3.5 w-3.5" />
          {t("account.connector.disconnect")}
        </Button>
      </div>
      {cut.error && <p className="mt-1 text-xs text-[hsl(var(--loss))]">{cut.error.message}</p>}
    </div>
  );
}
