"use client";

import { PageLoadingState } from "@/components/ui/page-state";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useWorkspaceId } from "@/hooks/useWorkspaceId";

import { DealsTab } from "./deals-tab";
import { EnterpriseTab } from "./enterprise-tab";
import { IcpsTab } from "./icps-tab";
import { OptimizationTab } from "./optimization-tab";
import { OverviewTab } from "./overview-tab";
import { ProspectsTab } from "./prospects-tab";
import { RepliesTab } from "./replies-tab";
import { SettingsTab } from "./settings-tab";

export function RevenueEnginePage() {
  const workspaceId = useWorkspaceId();

  return (
    <div className="h-full overflow-y-auto">
      <div className="space-y-6 p-6">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Revenue Engine</h1>
          <p className="text-sm text-muted-foreground">
            Apollo sources and enriches prospects; the engine researches, emails, handles replies,
            books meetings and coaches deals — with every send behind your approval until you
            validate it.
          </p>
        </div>
        {!workspaceId ? (
          <PageLoadingState message="Loading workspace…" />
        ) : (
          <Tabs defaultValue="overview">
            <TabsList className="flex-wrap">
              <TabsTrigger value="overview">Overview</TabsTrigger>
              <TabsTrigger value="icps">ICPs</TabsTrigger>
              <TabsTrigger value="prospects">Prospects</TabsTrigger>
              <TabsTrigger value="replies">Replies</TabsTrigger>
              <TabsTrigger value="deals">Deals</TabsTrigger>
              <TabsTrigger value="optimization">Optimization</TabsTrigger>
              <TabsTrigger value="enterprise">Enterprise</TabsTrigger>
              <TabsTrigger value="settings">Settings</TabsTrigger>
            </TabsList>
            <TabsContent value="overview" className="pt-4">
              <OverviewTab workspaceId={workspaceId} />
            </TabsContent>
            <TabsContent value="icps" className="pt-4">
              <IcpsTab workspaceId={workspaceId} />
            </TabsContent>
            <TabsContent value="prospects" className="pt-4">
              <ProspectsTab workspaceId={workspaceId} />
            </TabsContent>
            <TabsContent value="replies" className="pt-4">
              <RepliesTab workspaceId={workspaceId} />
            </TabsContent>
            <TabsContent value="deals" className="pt-4">
              <DealsTab workspaceId={workspaceId} />
            </TabsContent>
            <TabsContent value="optimization" className="pt-4">
              <OptimizationTab workspaceId={workspaceId} />
            </TabsContent>
            <TabsContent value="enterprise" className="pt-4">
              <EnterpriseTab workspaceId={workspaceId} />
            </TabsContent>
            <TabsContent value="settings" className="pt-4">
              <SettingsTab workspaceId={workspaceId} />
            </TabsContent>
          </Tabs>
        )}
      </div>
    </div>
  );
}
