provider "aws" {
  region = "eu-west-1"

  default_tags {
    tags = {
      Project     = "two-svc"
      Environment = "staging"
      ManagedBy   = "infrapilot"
    }
  }
}
