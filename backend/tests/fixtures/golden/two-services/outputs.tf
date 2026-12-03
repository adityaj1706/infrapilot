output "vpc_id" {
  value = aws_vpc.main.id
}

output "public_subnet_ids" {
  value = aws_subnet.public[*].id
}

output "private_subnet_ids" {
  value = aws_subnet.private[*].id
}

output "service_api_alb_dns_name" {
  value = aws_lb.api.dns_name
}

output "service_worker_alb_dns_name" {
  value = aws_lb.worker.dns_name
}

output "bucket_uploads_name" {
  value = aws_s3_bucket.uploads.id
}

output "bucket_uploads_arn" {
  value = aws_s3_bucket.uploads.arn
}

output "bucket_reports_name" {
  value = aws_s3_bucket.reports.id
}

output "bucket_reports_arn" {
  value = aws_s3_bucket.reports.arn
}

output "database_orders_address" {
  value = aws_db_instance.orders.address
}

output "database_orders_port" {
  value = aws_db_instance.orders.port
}

output "database_orders_secret_arn" {
  value = aws_db_instance.orders.master_user_secret[0].secret_arn
}
