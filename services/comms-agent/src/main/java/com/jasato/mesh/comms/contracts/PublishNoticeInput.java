package com.jasato.mesh.comms.contracts;

/**
 * A {@code publish-notice-input.v1} payload: the exact notice a human approved and the approval
 * token signed over it.
 *
 * @param actionId the notice's {@code action_id}, {@code -} and its language
 * @param approval compact JWS ({@code approval-claims.v1}); never logged or stored
 */
public record PublishNoticeInput(String actionId, NoticeDraft notice, String approval) {}
