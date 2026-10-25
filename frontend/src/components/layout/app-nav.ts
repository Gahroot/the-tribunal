import {
  BookOpen,
  CalendarCheck,
  Bot,
  Boxes,
  Calendar,
  ClipboardCheck,
  CreditCard,
  ClipboardList,
  Drama,
  FlaskConical,
  Gauge,
  Gift,
  Inbox,
  KanbanSquare,
  LayoutDashboard,
  Layers,
  Lightbulb,
  LucideIcon,
  Magnet,
  MapPin,
  Megaphone,
  MessageSquare,
  Phone,
  PhoneCall,
  Rocket,
  Settings,
  Sparkles,
  Star,
  UserSearch,
  Users,
  Zap,
} from "lucide-react";

/**
 * Central navigation metadata for the app shell (sidebar + command palette).
 *
 * IA: ~10 primary destinations — Today, Inbox, Conversations, Approvals,
 * Campaigns, Pipeline, Contacts, AI Agents, Insights (Dashboard/Scorecard/Deal
 * Coach/AI Suggestions), Settings — plus one Find Leads entry. Every other
 * route stays reachable through the collapsed "More" section or the command
 * palette.
 *
 * Flags control where each item renders: `sidebar` shows it in the app nav,
 * `commandPalette` keeps it searchable via ⌘K. Badge counts (nudges,
 * pending-actions) stay attached to the primary rows so they remain visible.
 */

export type AppNavBadgeKey = "nudges" | "pending-actions";

export interface AppNavItem {
  title: string;
  url: string;
  icon: LucideIcon;
  sidebar?: boolean;
  commandPalette?: boolean;
  devOnly?: boolean;
  badgeKey?: AppNavBadgeKey;
}

export interface AppNavSection {
  title: string;
  items: AppNavItem[];
  collapsible?: boolean;
  defaultOpen?: boolean;
  devOnly?: boolean;
}

/**
 * First-run setup entry (finding RF-002). Reused as the sidebar entry point to
 * the persistent "Finish setup" checklist at /onboarding: rendered only while
 * any checklist step is incomplete, so users can always find their way back to
 * finish setup (there is no auto-redirect anymore).
 */
export const setupNavItem: AppNavItem = {
  title: "Finish setup",
  url: "/onboarding",
  icon: Rocket,
  sidebar: true,
  commandPalette: true,
};

/** Primary destinations, shown first in the sidebar and the palette. */
export const workspaceNavItems: AppNavItem[] = [
  {
    title: "Today",
    url: "/today",
    icon: CalendarCheck,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Inbox",
    url: "/nudges",
    icon: Inbox,
    sidebar: true,
    commandPalette: true,
    badgeKey: "nudges",
  },
  {
    title: "Conversations",
    url: "/conversations",
    icon: MessageSquare,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Approvals",
    url: "/pending-actions",
    icon: ClipboardCheck,
    sidebar: true,
    commandPalette: true,
    badgeKey: "pending-actions",
  },
  {
    title: "Campaigns",
    url: "/campaigns",
    icon: Megaphone,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Pipeline",
    url: "/opportunities",
    icon: KanbanSquare,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Contacts",
    url: "/contacts",
    icon: Users,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "AI Agents",
    url: "/agents",
    icon: Bot,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Find Leads",
    url: "/find-leads",
    icon: MapPin,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Revenue Engine",
    url: "/revenue-engine",
    icon: Rocket,
    sidebar: true,
    commandPalette: true,
  },
];

/**
 * Find Leads sub-pages. The four lead-discovery entries collapse into the one
 * visible "Find Leads" row above; these deep links stay palette-only, so this
 * section renders no sidebar group (empty sections are filtered out).
 */
export const leadDiscoveryNavItems: AppNavItem[] = [
  {
    title: "Find Leads AI",
    url: "/find-leads-ai",
    icon: Sparkles,
    sidebar: false,
    commandPalette: true,
  },
  {
    title: "Ad Library",
    url: "/find-leads/ad-library",
    icon: Layers,
    sidebar: false,
    commandPalette: true,
  },
  {
    title: "People Search",
    url: "/find-leads/people",
    icon: UserSearch,
    sidebar: false,
    commandPalette: true,
  },
];

/** Reporting, coaching, and AI-recommendation surfaces, grouped under one "Insights" label. */
export const insightsNavItems: AppNavItem[] = [
  {
    title: "Dashboard",
    url: "/dashboard",
    icon: LayoutDashboard,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Scorecard",
    url: "/scorecard",
    icon: ClipboardList,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Deal Coach",
    url: "/deal-coach",
    icon: Gauge,
    sidebar: true,
    commandPalette: true,
  },
  {
    // One home for the AI feed: the mission queue never links /suggestions
    // (the backend today-queue has no suggestion kind), so it lives with the
    // other reporting surfaces here instead of folding into Today.
    title: "AI Suggestions",
    url: "/suggestions",
    icon: Lightbulb,
    sidebar: true,
    commandPalette: true,
  },
];

/**
 * Secondary destinations, collapsed into one "More" section by default and
 * always available in the command palette.
 */
export const moreNavItems: AppNavItem[] = [
  {
    title: "Assistant",
    url: "/assistant",
    icon: Sparkles,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Segments",
    url: "/segments",
    icon: Boxes,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Calls",
    url: "/calls",
    icon: Phone,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Practice Arena",
    url: "/agents/practice",
    icon: Drama,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Knowledge Base",
    url: "/knowledge",
    icon: BookOpen,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Offers",
    url: "/offers",
    icon: Gift,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Reviews",
    url: "/reviews",
    icon: Star,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Lead Magnets",
    url: "/lead-magnets",
    icon: Magnet,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Phone Numbers",
    url: "/phone-numbers",
    icon: PhoneCall,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Automations",
    url: "/automations",
    icon: Zap,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Experiments",
    url: "/experiments",
    icon: FlaskConical,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Calendar",
    url: "/calendar",
    icon: Calendar,
    sidebar: true,
    commandPalette: true,
  },
  {
    title: "Billing",
    url: "/billing",
    icon: CreditCard,
    sidebar: true,
    commandPalette: true,
  },
];

export const accountNavItems: AppNavItem[] = [
  {
    title: "Settings",
    url: "/settings",
    icon: Settings,
    sidebar: true,
    commandPalette: true,
  },
];

export const appNavSections: AppNavSection[] = [
  {
    title: "Workspace",
    items: workspaceNavItems,
  },
  {
    title: "Lead Discovery",
    items: leadDiscoveryNavItems,
  },
  {
    title: "Insights",
    items: insightsNavItems,
  },
  {
    title: "More",
    items: moreNavItems,
    collapsible: true,
    defaultOpen: false,
  },
  {
    title: "Account",
    items: accountNavItems,
  },
];

export const commandPaletteNavItems = appNavSections.flatMap((section) =>
  section.items.filter((item) => item.commandPalette)
);

export const breadcrumbLabels: Record<string, string> = {
  nudges: "Inbox",
  conversations: "Conversations",
  contacts: "Contacts",
  contact: "Contact",
  campaigns: "Campaigns",
  campaign: "Campaign",
  calls: "Calls",
  scorecard: "Receptionist Scorecard",
  dashboard: "Dashboard",
  assistant: "Assistant",
  agents: "AI Agents",
  practice: "Practice Arena",
  knowledge: "Knowledge Base",
  segments: "Segments",
  suggestions: "AI Suggestions",
  offers: "Offers",
  reviews: "Reviews",
  "lead-magnets": "Lead Magnets",
  "phone-numbers": "Phone Numbers",
  automations: "Automations",
  experiments: "Experiments",
  calendar: "Calendar",
  billing: "Billing",
  settings: "Settings",
  "find-leads": "Find Leads",
  "find-leads-ai": "Find Leads AI",
  "ad-library": "Ad Library",
  "pending-actions": "Approvals",
  opportunities: "Opportunities",
  "revenue-engine": "Revenue Engine",
  new: "New",
  create: "Create",
  sms: "SMS",
  voice: "Voice",
};

export function isNavItemVisible(item: AppNavItem) {
  return !item.devOnly || process.env.NODE_ENV !== "production";
}
