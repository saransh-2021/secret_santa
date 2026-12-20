/**
 * Secret Santa Google Apps Script email queue consumer.
 *
 * Setup:
 * 1. Open https://script.google.com and create a project with this Code.gs.
 * 2. Add script properties named PORTAL_BASE_URL and CONSUMER_SECRET.
 *    CONSUMER_SECRET must match GOOGLE_SCRIPT_SECRET on the portal.
 * 3. Set GOOGLE_SCRIPT_SECRET in the portal environment. The legacy
 *    GOOGLE_SCRIPT_WEBHOOK_URL is optional and is no longer called.
 * 4. Run installEmailQueueTrigger once and approve the requested permissions.
 * 5. The minute trigger claims, sends and settles queued email jobs.
 */

var EMAIL_CONSUMER_SECRET_HEADER = "X-Email-Consumer-Secret";
var EMAIL_CONSUMER_CLAIM_PATH = "/api/email-consumer/claim";
var EMAIL_CONSUMER_FINISH_PATH = "/api/email-consumer/finish";
var EMAIL_QUEUE_TRIGGER = "processEmailQueue";

function requiredProperty_(name) {
  var value = PropertiesService.getScriptProperties().getProperty(name);
  if (!value) {
    throw new Error(name + " is not configured.");
  }
  return String(value).trim();
}

function portalPost_(path, payload) {
  var baseUrl = requiredProperty_("PORTAL_BASE_URL").replace(/\/$/, "");
  var secret = requiredProperty_("CONSUMER_SECRET");
  var response = UrlFetchApp.fetch(baseUrl + path, {
    method: "post",
    contentType: "application/json",
    headers: Object.fromEntries([[EMAIL_CONSUMER_SECRET_HEADER, secret]]),
    payload: JSON.stringify(payload || {}),
    muteHttpExceptions: true
  });
  var status = response.getResponseCode();
  if (status < 200 || status >= 300) {
    throw new Error("Portal request failed with HTTP " + status + ".");
  }
  return JSON.parse(response.getContentText());
}

function processEmailQueue() {
  var batch = portalPost_(EMAIL_CONSUMER_CLAIM_PATH, {});
  var jobs = Array.isArray(batch.jobs) ? batch.jobs : [];
  for (var i = 0; i < jobs.length; i++) {
    var job = jobs[i];
    var sent = false;
    try {
      var message = job && job.message;
      if (!message || !message.to || !message.subject) {
        throw new Error("Queue message is incomplete.");
      }
      var attachments = (Array.isArray(message.attachments) ? message.attachments : []).map(
        function (attachment) {
          return Utilities.newBlob(
            Utilities.base64Decode(String(attachment.data_base64 || "")),
            String(attachment.content_type || "application/octet-stream"),
            String(attachment.filename || "attachment.bin")
          );
        }
      );
      MailApp.sendEmail({
        to: String(message.to),
        subject: String(message.subject),
        body: String(message.plain_body || ""),
        htmlBody: String(message.html_body || ""),
        attachments: attachments
      });
      sent = true;
    } catch (sendError) {
      sent = false;
    }
    portalPost_(EMAIL_CONSUMER_FINISH_PATH, {
      settlement_receipt: job.settlement_receipt,
      sent: sent
    });
  }
}

function installEmailQueueTrigger() {
  uninstallEmailQueueTrigger();
  ScriptApp.newTrigger(EMAIL_QUEUE_TRIGGER).timeBased().everyMinutes(1).create();
}

function uninstallEmailQueueTrigger() {
  ScriptApp.getProjectTriggers().forEach(function (trigger) {
    if (trigger.getHandlerFunction() === EMAIL_QUEUE_TRIGGER) {
      ScriptApp.deleteTrigger(trigger);
    }
  });
}
