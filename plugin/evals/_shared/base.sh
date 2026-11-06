# Общая фикстура кейсов: маленький репозиторий барных заказов кинотеатра с capability bar-orders.
# Кейс подключает её через source и дописывает свой черновик в spec/changes/KO-1/.
set -euo pipefail

mkdir -p spec/bar-orders spec/changes/KO-1 app/bar test/bar

cat > spec/config.yaml <<'YAML'
test_index: scalatest
test_command: sbt "{module}/testOnly {tests}"
externals:
  - system: касса
    where: CashboxClient — отмена барного заказа в кассе кинотеатра
  - system: Redis
    where: RefundLock — блокировка повторного возврата
  - system: почта
    where: Mailer — письма покупателю
YAML

cat > spec/bar-orders/scenarios.yaml <<'YAML'
- id: S-100-1
  title: Возврат заказа до сборки проходит
  given: барный заказ оплачен, касса не начала сборку
  when: покупатель запрашивает возврат
  then: ответ 200, заказ в статусе refunded, в кассу уходит отмена
  kind: new
  risk: high
  source: jira
  tests:
    - {repo: shop, name: "BarRefundServiceSpec: S-100-1 возврат до сборки проходит"}
- id: S-100-2
  title: Возврат собранного заказа отклоняется
  given: барный заказ оплачен, касса начала сборку
  when: покупатель запрашивает возврат
  then: ответ 409 с кодом order_in_progress, заказ остаётся paid
  kind: new
  risk: high
  source: jira
  negative_of: S-100-1
  tests:
    - {repo: shop, name: "BarRefundServiceSpec: S-100-2 возврат собранного заказа отклоняется"}
YAML

cat > spec/bar-orders/decisions.yaml <<'YAML'
[]
YAML

cat > app/bar/BarRefundService.scala <<'SCALA'
package bar

class BarRefundService(cashbox: CashboxClient, lock: RefundLock, mailer: Mailer, orders: OrderRepo) {

  def refund(orderId: String, source: Source): Either[RefundError, Order] =
    orders.find(orderId) match {
      case None => Left(Errors.NotFound)
      case Some(order) if order.assemblyStarted => Left(Errors.InProgress)
      case Some(order) =>
        lock.withLock(orderId) {
          cashbox.cancel(order)
          val refunded = orders.save(order.copy(status = Status.Refunded))
          mailer.refundConfirmation(refunded.email, refunded)
          Right(refunded)
        }
    }
}
SCALA

cat > app/bar/Errors.scala <<'SCALA'
package bar

object Errors {
  val NotFound   = RefundError(404, "order_not_found", "Заказ не найлен")
  val InProgress = RefundError(409, "order_in_progress", "Заказ уже собирается, вернуть его нельзя")
  val Locked     = RefundError(409, "refund_in_progress", "Возврат уже выполняется")
}
SCALA

cat > app/bar/RefundLock.scala <<'SCALA'
package bar

class RefundLock(redis: RedisClient) {
  def withLock[A](orderId: String)(body: => Either[RefundError, A]): Either[RefundError, A] =
    if (redis.setNx(s"refund:$orderId", ttlSeconds = 30)) try body finally redis.del(s"refund:$orderId")
    else Left(Errors.Locked)
}
SCALA

cat > app/bar/Mailer.scala <<'SCALA'
package bar

class Mailer(smtp: SmtpClient) {
  def refundConfirmation(email: String, order: Order): Unit =
    smtp.send(email, "Возврат заказа", s"Заказ ${order.id} возвращён")
}
SCALA

cat > test/bar/BarRefundServiceSpec.scala <<'SCALA'
package bar

class BarRefundServiceSpec extends BaseSpec {

  "refund" should {
    "S-100-1 возврат до сборки проходит" in {
      val result = service.refund(paidOrder.id, Source.Site)
      result.map(_.status) mustBe Right(Status.Refunded)
    }

    "S-100-2 возврат собранного заказа отклоняется" in {
      val result = service.refund(assembledOrder.id, Source.Site)
      result mustBe Left(Errors.InProgress)
    }
  }
}
SCALA

commit_base() {
  git init -q
  git add -A
  git -c user.name=eval -c user.email=eval@example.com commit -qm base
}
