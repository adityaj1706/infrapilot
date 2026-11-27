output "vpc_id" {
  value = aws_vpc.main.id
}

output "public_subnet_ids" {
  value = aws_subnet.public[*].id
}

output "private_subnet_ids" {
  value = aws_subnet.private[*].id
}

output "bucket_assets_name" {
  value = aws_s3_bucket.assets.id
}

output "bucket_assets_arn" {
  value = aws_s3_bucket.assets.arn
}

output "bucket_public_www_name" {
  value = aws_s3_bucket.public-www.id
}

output "bucket_public_www_arn" {
  value = aws_s3_bucket.public-www.arn
}
