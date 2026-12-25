/** Edge worker bindings (plan 0080 D4, D11). */
export type EdgeEnv = {
  SEVN_HOSTS: KVNamespace;
  HOST_DO: DurableObjectNamespace;
  TURN_SECRET?: string;
  TURN_URLS?: string;
  APNS_KEY_P8?: string;
  APNS_KEY_ID?: string;
  APNS_TEAM_ID?: string;
  APNS_TOPIC?: string;
  APNS_BASE_URL?: string;
};
