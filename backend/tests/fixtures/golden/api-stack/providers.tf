provider "aws" {
  region = "us-east-1"

  default_tags {
    tags = {
      Project     = "api-stack"
      Environment = "prod"
      ManagedBy   = "infrapilot"
    }
  }
}
