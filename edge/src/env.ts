/** Edge worker bindings (plan 0080 D4, D11). */
export type EdgeEnv = {
  SEVN_HOSTS: KVNamespace;
  HOST_DO: DurableObjectNamespace;
  TURN_SECRET?: string;
  TURN_URLS?: string;
  TURN_KEY_ID?: string;
  TURN_KEY_API_TOKEN?: string;
  APNS_KEY_P8?: string;
  APNS_KEY_ID?: string;
  APNS_TEAM_ID?: string;
  APNS_TOPIC?: string;
  APNS_LIVE_ACTIVITY_TOPIC?: string;
  APNS_BASE_URL?: string;
};
