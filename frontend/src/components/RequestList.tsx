import { useCallback, useRef, useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import styles from "./RequestList.module.css";
import { RequestComponent } from "./RequestComponent";
import Alert, { useAlert } from "./Alert";
import { useDownloads } from "../DownloadsContext";
import { requestName } from "../requestName";
import { isRetryActive } from "../retryHelpers";

function Requests() {
  const { t } = useTranslation();
  const { requests, clearRequests, removeRequest } = useDownloads();
  const { alertState, showAlert, hideAlert, confirmAction } = useAlert();
  const requestsRef = useRef(requests);
  requestsRef.current = requests;

  // Picks the dialog buttons: "OK/Abbrechen" is ambiguous when the question itself is "abbrechen?".
  const [cancellingKind, setCancellingKind] = useState<"none" | "download" | "retry">("none");

  const handleClearRequests = () => {
    setCancellingKind("none");
    showAlert(t("Alert.deleteRequests"), t("Alert.deleteRequestsMessage"));
  };

  const handleCloseRequest = useCallback((uniqueId: string) => {
    const request = requestsRef.current.find((item) => item.unique_id === uniqueId);
    if (request && isRetryActive(request)) {
      setCancellingKind("retry");
      showAlert(
        t("Alert.cancelRetry"),
        t("Alert.cancelRetryMessage", { title: requestName(request) }),
        uniqueId
      );
      return;
    }
    const active = request?.status === "pending" || request?.status === "queued";
    setCancellingKind(active ? "download" : "none");
    showAlert(
      t(active ? "Alert.cancelRequest" : "Alert.deleteRequest"),
      t(active ? "Alert.cancelRequestMessage" : "Alert.deleteRequestMessage", { title: request ? requestName(request) : "" }),
      uniqueId
    );
  }, [showAlert, t]);

  const handleConfirmAction = () => {
    if (alertState.requestId !== null) {
      removeRequest(String(alertState.requestId));
    } else {
      clearRequests();
    }
  };

  return (
    <div className={styles.root}>
      <h2>
        <Trans i18nKey="Requests.requests">Requests</Trans>
      </h2>
      <button onClick={handleClearRequests} className={styles.clearButton}>
        <Trans i18nKey="Requests.clearRequests">Clear Requests</Trans>
      </button>
      <ul>
        {requests.map((request) => (
          <li key={request.unique_id} id={`request-${request.unique_id}`}>
            <RequestComponent
              request={request}
              onClose={handleCloseRequest}
            />
          </li>
        ))}
      </ul>
      <Alert
        isOpen={alertState.isOpen}
        title={alertState.title}
        message={alertState.message}
        onConfirm={() => confirmAction(handleConfirmAction)}
        onCancel={hideAlert}
        {...(alertState.requestId === null
          ? {}
          : cancellingKind === "retry"
            ? { confirmLabel: t("Alert.cancelRetryConfirm"), cancelLabel: t("Alert.keepRetrying"), danger: true }
            : cancellingKind === "download"
              ? { confirmLabel: t("Alert.cancelRequestConfirm"), cancelLabel: t("Alert.keepDownloading"), danger: true }
              : { confirmLabel: t("Alert.removeConfirm") })}
      />
    </div>
  );
}

export default Requests;
