/**
 * Verification of the human approval token (compact JWS, ES256, {@code approval-claims.v1}) that
 * every side effect of this agent needs: pinned keys only, fixed reason codes in the order the Go
 * ops-agent checks them, and a binding to the exact action, incident and payload. Nothing here
 * fetches a key or echoes a token.
 */
package com.jasato.mesh.comms.approval;
