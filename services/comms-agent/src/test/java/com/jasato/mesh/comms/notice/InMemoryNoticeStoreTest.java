package com.jasato.mesh.comms.notice;

class InMemoryNoticeStoreTest extends NoticeStoreContract {

  @Override
  NoticeStore store() {
    return new InMemoryNoticeStore();
  }

  @Override
  int rows(NoticeStore store, String noticeId) {
    return (int) store.latest(100).stream().filter(n -> n.noticeId().equals(noticeId)).count();
  }
}
