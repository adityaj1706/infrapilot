# Bucket "assets": AWS appends a unique suffix to the prefix, because
# S3 bucket names are global across all accounts.
resource "aws_s3_bucket" "assets" {
  bucket_prefix = "site-assets-dev-assets-"
}

resource "aws_s3_bucket_public_access_block" "assets" {
  bucket = aws_s3_bucket.assets.id

  block_public_acls       = true
  ignore_public_acls      = true
  block_public_policy     = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "assets" {
  bucket = aws_s3_bucket.assets.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "assets" {
  bucket = aws_s3_bucket.assets.id

  versioning_configuration {
    status = "Enabled"
  }
}

# Bucket "public-www": AWS appends a unique suffix to the prefix, because
# S3 bucket names are global across all accounts.
resource "aws_s3_bucket" "public-www" {
  bucket_prefix = "site-assets-dev-public-www-"
}

resource "aws_s3_bucket_public_access_block" "public-www" {
  bucket = aws_s3_bucket.public-www.id

  block_public_acls       = true
  ignore_public_acls      = true
  block_public_policy     = false
  restrict_public_buckets = false
}

resource "aws_s3_bucket_policy" "public-www" {
  bucket = aws_s3_bucket.public-www.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "PublicRead"
      Effect    = "Allow"
      Principal = "*"
      Action    = "s3:GetObject"
      Resource  = "${aws_s3_bucket.public-www.arn}/*"
    }]
  })

  # S3 rejects a public policy while BlockPublicPolicy is still on.
  depends_on = [aws_s3_bucket_public_access_block.public-www]
}
