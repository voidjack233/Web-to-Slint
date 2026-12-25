let reportCount = 0;
let isProduction = true;
let stripeConnected = true;
let slackConnected = true;
let githubConnected = false;
let datadogConnected = false;

const navOverview = document.getElementById("nav-overview");
const navRevenue = document.getElementById("nav-revenue");
const navCustomers = document.getElementById("nav-customers");
const navActivity = document.getElementById("nav-activity");
const navReports = document.getElementById("nav-reports");
const navIntegrations = document.getElementById("nav-integrations");
const navSettings = document.getElementById("nav-settings");
const viewAllLink = document.getElementById("view-all-link");

const viewOverview = document.getElementById("view-overview");
const viewRevenue = document.getElementById("view-revenue");
const viewCustomers = document.getElementById("view-customers");
const viewActivity = document.getElementById("view-activity");
const viewReports = document.getElementById("view-reports");
const viewIntegrations = document.getElementById("view-integrations");
const viewSettings = document.getElementById("view-settings");

const pageTitle = document.getElementById("page-title");
const pageSubtitle = document.getElementById("page-subtitle");
const rangeSelect = document.getElementById("range-select");
const newReportBtn = document.getElementById("new-report-btn");
const updatedLabel = document.getElementById("updated-label");

const workspaceToggle = document.getElementById("workspace-toggle");
const workspaceDot = document.getElementById("workspace-dot");
const workspaceName = document.getElementById("workspace-name");
const workspaceMeta = document.getElementById("workspace-meta");
const healthStatus = document.getElementById("health-status");

const kpiRevVal = document.getElementById("kpi-rev-val");
const kpiRevPill = document.getElementById("kpi-rev-pill");
const kpiRevCmp = document.getElementById("kpi-rev-cmp");
const kpiUsrVal = document.getElementById("kpi-usr-val");
const kpiUsrPill = document.getElementById("kpi-usr-pill");
const kpiUsrCmp = document.getElementById("kpi-usr-cmp");
const kpiCnvVal = document.getElementById("kpi-cnv-val");
const kpiCnvPill = document.getElementById("kpi-cnv-pill");
const kpiCnvCmp = document.getElementById("kpi-cnv-cmp");
const kpiErrVal = document.getElementById("kpi-err-val");

const actReport = document.getElementById("act-report");
const actReportTitle = document.getElementById("act-report-title");
const actReportMeta = document.getElementById("act-report-meta");

const filterAll = document.getElementById("filter-all");
const filterActive = document.getElementById("filter-active");
const filterPending = document.getElementById("filter-pending");
const custCount = document.getElementById("cust-count");
const cust1 = document.getElementById("cust-1");
const cust2 = document.getElementById("cust-2");
const cust3 = document.getElementById("cust-3");
const cust4 = document.getElementById("cust-4");
const cust5 = document.getElementById("cust-5");

const reportNameInput = document.getElementById("report-name-input");
const reportFormatSelect = document.getElementById("report-format-select");
const createReportBtn = document.getElementById("create-report-btn");
const reportStatus = document.getElementById("report-status");
const repCustomRow = document.getElementById("rep-custom-row");
const repCustomName = document.getElementById("rep-custom-name");
const repCustomFmt = document.getElementById("rep-custom-fmt");
const repCustomRange = document.getElementById("rep-custom-range");

const intStripeBtn = document.getElementById("int-stripe-btn");
const intSlackBtn = document.getElementById("int-slack-btn");
const intGithubBtn = document.getElementById("int-github-btn");
const intDatadogBtn = document.getElementById("int-datadog-btn");

const setName = document.getElementById("set-name");
const setRegion = document.getElementById("set-region");
const setMaint = document.getElementById("set-maint");
const saveSettingsBtn = document.getElementById("save-settings-btn");
const settingsStatus = document.getElementById("settings-status");

function resetRoute(title, subtitle) {
  navOverview.classList.remove("active");
  navRevenue.classList.remove("active");
  navCustomers.classList.remove("active");
  navActivity.classList.remove("active");
  navReports.classList.remove("active");
  navIntegrations.classList.remove("active");
  navSettings.classList.remove("active");

  viewOverview.style.display = "none";
  viewRevenue.style.display = "none";
  viewCustomers.style.display = "none";
  viewActivity.style.display = "none";
  viewReports.style.display = "none";
  viewIntegrations.style.display = "none";
  viewSettings.style.display = "none";

  pageTitle.textContent = title;
  pageSubtitle.textContent = subtitle;
}

navOverview.addEventListener("click", (e) => {
  e.preventDefault();
  resetRoute("Dashboard", "Real-time system & revenue overview");
  navOverview.classList.add("active");
  viewOverview.style.display = "";
});

navRevenue.addEventListener("click", (e) => {
  e.preventDefault();
  resetRoute("Revenue", "Recurring billing, MRR growth & forecasts");
  navRevenue.classList.add("active");
  viewRevenue.style.display = "";
});

navCustomers.addEventListener("click", (e) => {
  e.preventDefault();
  resetRoute("Customers", "Active accounts, plans & retention");
  navCustomers.classList.add("active");
  viewCustomers.style.display = "";
});

navActivity.addEventListener("click", (e) => {
  e.preventDefault();
  resetRoute("Activity", "Full workspace audit trail & platform events");
  navActivity.classList.add("active");
  viewActivity.style.display = "";
});

viewAllLink.addEventListener("click", (e) => {
  e.preventDefault();
  resetRoute("Activity", "Full workspace audit trail & platform events");
  navActivity.classList.add("active");
  viewActivity.style.display = "";
});

navReports.addEventListener("click", (e) => {
  e.preventDefault();
  resetRoute("Reports", "Scheduled exports & custom analytics");
  navReports.classList.add("active");
  viewReports.style.display = "";
});

navIntegrations.addEventListener("click", (e) => {
  e.preventDefault();
  resetRoute("Integrations", "Connected webhooks, APIs & services");
  navIntegrations.classList.add("active");
  viewIntegrations.style.display = "";
});

navSettings.addEventListener("click", (e) => {
  e.preventDefault();
  resetRoute("Settings", "Workspace preferences & SLA targets");
  navSettings.classList.add("active");
  viewSettings.style.display = "";
});

rangeSelect.addEventListener("change", () => {
  const val = rangeSelect.value;
  if (val === "Last 7 days") {
    kpiRevVal.textContent = "$21,480";
    kpiRevPill.textContent = "+5.2%";
    kpiRevCmp.textContent = "vs prior 7 days";
    kpiUsrVal.textContent = "6,184";
    kpiUsrPill.textContent = "+3.9%";
    kpiUsrCmp.textContent = "vs prior 7 days";
    kpiCnvVal.textContent = "4.9%";
    kpiCnvPill.textContent = "+0.2pp";
    kpiCnvCmp.textContent = "vs prior 7 days";
    kpiErrVal.textContent = "99.98%";
  } else if (val === "Quarter to date") {
    kpiRevVal.textContent = "$248,900";
    kpiRevPill.textContent = "+18.7%";
    kpiRevCmp.textContent = "vs last quarter";
    kpiUsrVal.textContent = "38,710";
    kpiUsrPill.textContent = "+14.3%";
    kpiUsrCmp.textContent = "vs last quarter";
    kpiCnvVal.textContent = "4.4%";
    kpiCnvPill.textContent = "+0.3pp";
    kpiCnvCmp.textContent = "vs last quarter";
    kpiErrVal.textContent = "99.91%";
  } else {
    kpiRevVal.textContent = "$84,210";
    kpiRevPill.textContent = "+12.4%";
    kpiRevCmp.textContent = "vs last month";
    kpiUsrVal.textContent = "14,392";
    kpiUsrPill.textContent = "+8.1%";
    kpiUsrCmp.textContent = "vs last month";
    kpiCnvVal.textContent = "4.7%";
    kpiCnvPill.textContent = "+0.6pp";
    kpiCnvCmp.textContent = "vs last month";
    kpiErrVal.textContent = "99.94%";
  }
});

newReportBtn.addEventListener("click", () => {
  resetRoute("Reports", "Scheduled exports & custom analytics");
  navReports.classList.add("active");
  viewReports.style.display = "";
});

createReportBtn.addEventListener("click", () => {
  reportCount++;
  const rawName = reportNameInput.value;
  const name = rawName === "" ? `Report #${reportCount}` : rawName;
  const fmt = reportFormatSelect.value;
  const range = rangeSelect.value;

  repCustomName.textContent = name;
  repCustomFmt.textContent = fmt;
  repCustomRange.textContent = range;
  repCustomRow.style.display = "";
  reportStatus.textContent = `Generated ${name} (${fmt})`;

  actReportTitle.textContent = `${name} generated (${range})`;
  actReportMeta.textContent = `Reports • ${fmt} ready`;
  actReport.style.display = "";
  updatedLabel.textContent = `Updated • ${reportCount} report(s) created`;
});

filterAll.addEventListener("click", () => {
  filterAll.classList.add("active");
  filterActive.classList.remove("active");
  filterPending.classList.remove("active");
  cust1.style.display = "";
  cust2.style.display = "";
  cust3.style.display = "";
  cust4.style.display = "";
  cust5.style.display = "";
  custCount.textContent = "Showing 5 accounts";
});

filterActive.addEventListener("click", () => {
  filterAll.classList.remove("active");
  filterActive.classList.add("active");
  filterPending.classList.remove("active");
  cust1.style.display = "";
  cust2.style.display = "";
  cust3.style.display = "";
  cust4.style.display = "none";
  cust5.style.display = "none";
  custCount.textContent = "Showing 3 active accounts";
});

filterPending.addEventListener("click", () => {
  filterAll.classList.remove("active");
  filterActive.classList.remove("active");
  filterPending.classList.add("active");
  cust1.style.display = "none";
  cust2.style.display = "none";
  cust3.style.display = "none";
  cust4.style.display = "";
  cust5.style.display = "";
  custCount.textContent = "Showing 2 pending accounts";
});

intStripeBtn.addEventListener("click", () => {
  stripeConnected = !stripeConnected;
  intStripeBtn.textContent = stripeConnected ? "Connected" : "Connect";
  intStripeBtn.classList.toggle("secondary-btn", stripeConnected);
  intStripeBtn.classList.toggle("primary-btn", !stripeConnected);
});

intSlackBtn.addEventListener("click", () => {
  slackConnected = !slackConnected;
  intSlackBtn.textContent = slackConnected ? "Connected" : "Connect";
  intSlackBtn.classList.toggle("secondary-btn", slackConnected);
  intSlackBtn.classList.toggle("primary-btn", !slackConnected);
});

intGithubBtn.addEventListener("click", () => {
  githubConnected = !githubConnected;
  intGithubBtn.textContent = githubConnected ? "Connected" : "Connect";
  intGithubBtn.classList.toggle("secondary-btn", githubConnected);
  intGithubBtn.classList.toggle("primary-btn", !githubConnected);
});

intDatadogBtn.addEventListener("click", () => {
  datadogConnected = !datadogConnected;
  intDatadogBtn.textContent = datadogConnected ? "Connected" : "Connect";
  intDatadogBtn.classList.toggle("secondary-btn", datadogConnected);
  intDatadogBtn.classList.toggle("primary-btn", !datadogConnected);
});

saveSettingsBtn.addEventListener("click", () => {
  const name = setName.value === "" ? "Production" : setName.value;
  const region = setRegion.value;
  const maint = setMaint.checked;

  workspaceName.textContent = name;
  workspaceMeta.textContent = maint ? `${region} • Maintenance` : `${region} • Healthy`;
  workspaceDot.classList.toggle("status-warning", maint);
  workspaceDot.classList.toggle("status-success", !maint);
  healthStatus.textContent = maint ? "Degraded" : "Operational";
  healthStatus.classList.toggle("pill-warning", maint);
  healthStatus.classList.toggle("pill-success", !maint);
  settingsStatus.textContent = "Settings saved.";
});

workspaceToggle.addEventListener("click", () => {
  isProduction = !isProduction;
  if (isProduction) {
    workspaceName.textContent = "Production";
    workspaceMeta.textContent = "us-east-1 • Healthy";
    workspaceDot.classList.remove("status-warning");
    workspaceDot.classList.add("status-success");
    healthStatus.textContent = "Operational";
    healthStatus.classList.remove("pill-warning");
    healthStatus.classList.add("pill-success");
  } else {
    workspaceName.textContent = "Staging";
    workspaceMeta.textContent = "eu-west-1 • Testing";
    workspaceDot.classList.remove("status-success");
    workspaceDot.classList.add("status-warning");
    healthStatus.textContent = "Degraded";
    healthStatus.classList.remove("pill-success");
    healthStatus.classList.add("pill-warning");
  }
});
