// Writes the demo credentials (mock services) as an n8n import file, from environment
// variables, to the path given as argv[2]. Runs once at bootstrap; the file is a mktemp file
// that is deleted right after `n8n import:credentials` has encrypted it into the database.
"use strict";
const fs = require("fs");

const env = (name) => {
  const value = process.env[name];
  if (!value) throw new Error(`${name} is not set`);
  return value;
};

const credentials = [
  { id: "opsApiToken00001", name: "Ops API token", type: "httpHeaderAuth",
    data: { name: "X-Api-Key", value: env("OPS_API_TOKEN") } },
  { id: "webhookToken0001", name: "Inbound webhook token", type: "httpHeaderAuth",
    data: { name: "X-Webhook-Token", value: env("N8N_WEBHOOK_TOKEN") } },
  { id: "hubspotMock00001", name: "HubSpot (mock CRM)", type: "hubspotAppToken",
    data: { appToken: env("CRM_MOCK_TOKEN") } },
  { id: "slackMock0000001", name: "Slack (mock chat)", type: "slackApi",
    data: { accessToken: env("CHAT_MOCK_TOKEN") } },
  { id: "smtpMailpit00001", name: "Outbound SMTP (Mailpit)", type: "smtp",
    data: { user: env("MAILPIT_USER"), password: env("MAILPIT_PASSWORD"), host: "mailpit",
            port: 1025, secure: false, disableStartTls: true } },
  { id: "mailpitApi000001", name: "Mailpit API", type: "httpBasicAuth",
    data: { user: env("MAILPIT_USER"), password: env("MAILPIT_PASSWORD") } },
  // Placeholder so the Gmail branch can be published; connect it in the UI to use Gmail.
  { id: "gmailAccount0001", name: "Gmail account (not connected)", type: "gmailOAuth2",
    data: { clientId: "", clientSecret: "" } },
];

fs.writeFileSync(process.argv[2], JSON.stringify(credentials), { mode: 0o600 });
