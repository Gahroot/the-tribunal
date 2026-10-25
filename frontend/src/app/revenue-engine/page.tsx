import type { Metadata } from "next";

import { AppSidebar } from "@/components/layout/app-sidebar";
import { RevenueEnginePage } from "@/components/revenue-engine/revenue-engine-page";

export const metadata: Metadata = {
  title: "Revenue Engine",
  description: "Apollo-powered prospecting, outreach, replies, deals and optimization.",
};

export default function RevenueEngineRoute() {
  return (
    <AppSidebar>
      <RevenueEnginePage />
    </AppSidebar>
  );
}
