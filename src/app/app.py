"""Flask application for GEOmetadb dataset queries."""
import json
import datetime
from dataclasses import asdict

import numpy as np
import requests
from flasgger import Swagger
from flask import Flask, request, jsonify
from flask_sqlalchemy import SQLAlchemy

from src.app.swagger_template import swagger_template
from src.config.config import Config
from src.config.configure_log_file import configure_log_file
from src.db.linkers.chained_dataset_linker import ChainedDatasetLinker
from src.db.linkers.elink_dataset_linker import ELinkDatasetLinker
from src.db.linkers.europepmc_dataset_linker import EuropePMCDatasetLinker
from src.db.loaders.GEOmetadbBackfillerGSELoader import GEOmetadbBackfillerGSELoader
from src.db.loaders.chained_gse_loader import ChainedGSELoader
from src.db.loaders.chained_gsm_loader import ChainedGSMLoader
from src.db.loaders.ncbi_gse_loader import NCBIGSELoader
from src.db.loaders.ncbi_gsm_loader import NCBIGSMLoader
from src.db.models import mapper_registry
from src.db.models.gse import GSE_DTO, GSE
from src.db.models.gsm import GSM
from src.db.repositories.gse_repository import GSERepository
from src.db.repositories.gsm_repository import GSMRepository
from src.search.datasets_esearch import DatasetsSearch, DatasetSearchFilters
from src.search.models import PaginatedDatasets
from src.semantic_search.embeddings_service import EmbeddingsServiceError
from src.semantic_search.semantic_search import SemanticSearcher

app = Flask(__name__)
swagger = Swagger(app, template=swagger_template)
CONFIG = Config(test=False)
CONFIG.archive_parser_chunk_size = 1
app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite:///{CONFIG.geometadb_path}"

db = SQLAlchemy(metadata=mapper_registry.metadata)
db.init_app(app)

gse_repository = GSERepository(CONFIG.geometadb_path)
gsm_repository = GSMRepository(CONFIG.geometadb_path)
semantic_search = SemanticSearcher(CONFIG)

configure_log_file()

logger = app.logger


def log_request(r):
    return f'addr:{r.remote_addr} args:{json.dumps(r.args)}'


def create_chained_linker(http_session):
    europepmc_dataset_linker = EuropePMCDatasetLinker(http_session)
    elink_dataset_linker = ELinkDatasetLinker(http_session)
    return ChainedDatasetLinker(elink_dataset_linker, europepmc_dataset_linker)


def _link_pubmed_to_gse(pubmed_ids: list[str], http_session) -> dict[str, list[str]]:
    """
    Helper function to link PubMed IDs to GSE accessions.

    :param pubmed_ids: List of PubMed IDs
    :param http_session: HTTP session to use for requests
    :return: Dictionary mapping PubMed IDs to GSE accessions
    """
    dataset_linker = create_chained_linker(http_session)

    pubmed_to_gse = dataset_linker.link_to_datasets_mapped(pubmed_ids)

    filtered_result = {
        pubmed_id: [acc for acc in accessions if acc.startswith("GSE")]
        for pubmed_id, accessions in pubmed_to_gse.items()
    }

    return filtered_result


def _get_gse_details(gse_accessions: list[str], http_session) -> list[GSE]:
    """
    Helper function to retrieve GSE details by accession numbers.

    :param gse_accessions: List of GSE accession numbers
    :param http_session: HTTP session to use for requests
    :return: List of GSE objects
    """
    chained_loader = ChainedGSELoader(
        gse_repository,
        GEOmetadbBackfillerGSELoader(CONFIG, gse_repository, gsm_repository),
        NCBIGSELoader(http_session)
    )
    return chained_loader.get_gses(gse_accessions)


def _get_gsm_details(gsm_accessions: list[str], http_session) -> list[GSM]:
    """
    Helper function to retrieve GSM details by accession numbers.

    :param gsm_accessions: List of GSM accession numbers
    :param http_session: HTTP session to use for requests
    :return: List of GSM objects
    """
    chained_loader = ChainedGSMLoader(
        gsm_repository,
        NCBIGSMLoader(http_session, gsm_repository)
    )
    return chained_loader.get_gsms(gsm_accessions)

@app.route("/")
def health_check():
    """
    GET endpoint to check if the service is running.
    ---
    summary: Health check
    description: Returns a plain-text message confirming the service is up.
    responses:
      200:
        description: Service is running
        schema:
          type: string
          example: "The PubTrends Datasets Service is running"
    """
    return "The PubTrends Datasets Service is running", 200


@app.route('/pubmed-to-gse', methods=['POST'])
def get_pubmed_to_gse():
    """
    POST endpoint to retrieve GSE accession numbers associated with PubMed IDs.
    ---
    summary: Get GSE accession numbers for PubMed IDs
    description: |
      Retrieves a mapping of PubMed IDs to their associated Gene Expression Omnibus Series (GSE) accession numbers.
      Provide JSON array of PubMed IDs in request body.
    parameters:
      - name: body
        in: body
        required: true
        description: JSON array of PubMed IDs
        schema:
          type: object
          properties:
            pubmed_ids:
              type: array
              items:
                type: string
          example:
            pubmed_ids: ["30530648", "31018141"]
    responses:
      200:
        description: Successful response with mapping of PubMed IDs to GSE accessions
        schema:
          type: object
          additionalProperties:
            type: array
            items:
              type: string
        examples:
          application/json:
            "30530648": ["GSE116672"]
            "31018141": ["GSE127884", "GSE127892", "GSE127893"]
      400:
        description: Bad request - missing or invalid PubMed IDs
        schema:
          type: object
          properties:
            error:
              type: string
              example: "pubmed_ids parameter is required"
        examples:
          application/json:
            error: "pubmed_ids parameter is required"
    """
    logger.info(f'/pubmed-to-gse {log_request(request)}')

    data = request.get_json()
    if not data or 'pubmed_ids' not in data:
        logger.error(f'/pubmed-to-gse error {log_request(request)}')
        return jsonify({"error": "pubmed_ids parameter is required"}), 400
    pubmed_ids = data['pubmed_ids']
    if not isinstance(pubmed_ids, list):
        return jsonify({"error": "pubmed_ids must be an array"}), 400
    pubmed_ids = [str(pid).strip() for pid in pubmed_ids if str(pid).strip()]

    if not pubmed_ids:
        return jsonify({"error": "At least one valid PubMed ID is required"}), 400

    try:
        with requests.Session() as http_session:
            pubmed_to_gse = _link_pubmed_to_gse(pubmed_ids, http_session)
            return jsonify(pubmed_to_gse)

    except Exception as e:
        logger.exception(f'/pubmed-to-gse exception {e}')
        return jsonify({"error": str(e)}), 500

@app.route('/pubmed-to-gse-flat', methods=['POST'])
def get_pubmed_to_gse_flat():
    """
    POST endpoint to retrieve a list of GSE accession numbers for PubMed IDs.
    ---
    summary: Get a ist of GSE accession numbers for PubMed IDs
    description: |
      Retrieves Gene Expression Omnibus Series (GSE) accession numbers linked to the provided PubMed IDs.
      The response is a list of unique dataset accessions.
      Provide JSON array of PubMed IDs in request body.
    parameters:
      - name: body
        in: body
        required: true
        description: JSON array of PubMed IDs
        schema:
          type: object
          properties:
            pubmed_ids:
              type: array
              items:
                type: string
          example:
            pubmed_ids: ["30530648", "31018141"]
    responses:
      200:
        description: Successful response with a list of GSE accessions
        schema:
          type: array
          items:
            type: string
        examples:
          application/json:
            - "GSE116672"
            - "GSE127884"
            - "GSE127892"
            - "GSE127893"
      400:
        description: Bad request - missing or invalid PubMed IDs
        schema:
          type: object
          properties:
            error:
              type: string
              example: "pubmed_ids parameter is required"
        examples:
          application/json:
            error: "pubmed_ids parameter is required"
    """
    logger.info(f'/pubmed-to-gse-flat {log_request(request)}')

    data = request.get_json()
    if not data or 'pubmed_ids' not in data:
        logger.error(f'/pubmed-to-gse-flat error {log_request(request)}')
        return jsonify({"error": "pubmed_ids parameter is required"}), 400
    pubmed_ids = data['pubmed_ids']
    if not isinstance(pubmed_ids, list):
        return jsonify({"error": "pubmed_ids must be an array"}), 400
    pubmed_ids = [str(pid).strip() for pid in pubmed_ids if str(pid).strip()]

    if not pubmed_ids:
        return jsonify({"error": "At least one valid PubMed ID is required"}), 400

    try:
        with requests.Session() as http_session:
            linker = create_chained_linker(http_session)
            gse_ids = linker.link_to_datasets(pubmed_ids)
            return jsonify([gse_id for gse_id in gse_ids if gse_id.startswith("GSE")])

    except Exception as e:
        logger.exception(f'/pubmed-to-gse-flat exception {e}')
        return jsonify({"error": str(e)}), 500

@app.route('/gse-details', methods=['POST'])
def get_gse_details():
    """
    POST endpoint to retrieve detailed GSE objects by GSE accession numbers.
    ---
    summary: Get detailed GSE information by accession numbers
    description: |
      Retrieves detailed Gene Expression Omnibus Series (GSE) dataset information for the provided GSE accession numbers.
      Provide JSON array of GSE accessions in request body.
    parameters:
      - name: body
        in: body
        required: true
        description: JSON array of GSE accessions
        schema:
          type: object
          properties:
            gse_accessions:
              type: array
              items:
                type: string
          example:
            gse_accessions: ["GSE116672", "GSE127884"]
    responses:
      200:
        description: Successful response with list of detailed GSE datasets
        schema:
          type: array
          items:
            $ref: '#/definitions/GSE'
        examples:
          application/json:
            - gse: "GSE116672"
              title: "Gene expression analysis"
              status: "Public on Jan 01 2020"
              pubmed_id: 30530648
            - gse: "GSE127884"
              title: "Another dataset"
              status: "Public on Feb 01 2020"
              pubmed_id: 31018141
      400:
        description: Bad request - missing or invalid GSE accessions
        schema:
          type: object
          properties:
            error:
              type: string
              example: "gse_accessions parameter is required"
        examples:
          application/json:
            error: "gse_accessions parameter is required"
    """
    logger.info(f'/gse-details {log_request(request)}')

    data = request.get_json()
    if not data or 'gse_accessions' not in data:
        logger.error(f'/gse-details error {log_request(request)}')
        return jsonify({"error": "gse_accessions parameter is required"}), 400
    gse_accessions = data['gse_accessions']
    if not isinstance(gse_accessions, list):
        return jsonify({"error": "gse_accessions must be an array"}), 400
    gse_accessions = [str(acc).strip() for acc in gse_accessions if str(acc).strip()]

    if not gse_accessions:
        return jsonify({"error": "At least one valid GSE accession is required"}), 400

    try:
        with requests.Session() as http_session:
            gse_objects = _get_gse_details(gse_accessions, http_session)
            result = [asdict(GSE_DTO(gse)) for gse in gse_objects]
            return jsonify(result)

    except Exception as e:
        logger.exception(f'/gse-details exception {e}')
        return jsonify({"error": str(e)}), 500


@app.route('/gsm-details', methods=['POST'])
def get_gsm_details():
    """
    POST endpoint to retrieve detailed GSM objects by GSM accession numbers.
    ---
    summary: Get detailed GSM information by accession numbers
    description: |
      Retrieves detailed Gene Expression Omnibus Sample (GSM) information for the provided GSM accession numbers.
      Provide JSON array of GSM accessions in request body.
    parameters:
      - name: body
        in: body
        required: true
        description: JSON array of GSM accessions
        schema:
          type: object
          properties:
            gsm_accessions:
              type: array
              items:
                type: string
          example:
            gsm_accessions: ["GSM123456", "GSM789012"]
    responses:
      200:
        description: Successful response with list of detailed GSM samples
        schema:
          type: array
          items:
            $ref: '#/definitions/GSM'
        examples:
          application/json:
            - gsm: "GSM123456"
              title: "Sample 1"
              series_id: "GSE12345"
              status: "Public on Jan 01 2020"
            - gsm: "GSM789012"
              title: "Sample 2"
              series_id: "GSE78901"
              status: "Public on Feb 01 2020"
      400:
        description: Bad request - missing or invalid GSM accessions
        schema:
          type: object
          properties:
            error:
              type: string
              example: "gsm_accessions parameter is required"
        examples:
          application/json:
            error: "gsm_accessions parameter is required"
    """
    logger.info(f'/gsm-details {log_request(request)}')

    data = request.get_json()
    if not data or 'gsm_accessions' not in data:
        logger.error(f'/gsm-details error {log_request(request)}')
        return jsonify({"error": "gsm_accessions parameter is required"}), 400
    gsm_accessions = data['gsm_accessions']
    if not isinstance(gsm_accessions, list):
        return jsonify({"error": "gsm_accessions must be an array"}), 400
    gsm_accessions = [str(acc).strip() for acc in gsm_accessions if str(acc).strip()]

    if not gsm_accessions:
        return jsonify({"error": "At least one valid GSM accession is required"}), 400

    try:
        with requests.Session() as http_session:
            gsm_objects = _get_gsm_details(gsm_accessions, http_session)
            result = [asdict(gsm) for gsm in gsm_objects]
            return jsonify(result)

    except Exception as e:
        logger.exception(f'/gsm-details exception {e}')
        return jsonify({"error": str(e)}), 500


@app.route('/relevant-datasets', methods=['POST'])
def get_relevant_datasets():
    """
    POST endpoint to retrieve most relevant datasets for a query and GSE accession numbers.
    ---
    summary: Get relevant GSE datasets with relevance scores
    description: |
      Retrieves Gene Expression Omnibus Series (GSE) datasets for the provided GSE accession
      numbers, then ranks them by cosine similarity between the query embedding and dataset text
      (title, summary, overall design).
      Endpoint path: /relevant-datasets
    parameters:
      - name: body
        in: body
        required: true
        schema:
          type: object
          properties:
            gse_ids:
              type: array
              items:
                type: string
              example:
                - "GSE116672"
                - "GSE127884"
            query:
              type: string
              example: "mouse brain"
          required:
            - gse_ids
            - query
          example:
            gse_ids:
              - "GSE116672"
              - "GSE127884"
              - "GSE137444"
            query: "mouse brain"
    responses:
      200:
        description: Successful response with list of dataset IDs and relevance scores
        schema:
          type: array
          items:
            type: object
            properties:
              gse_accession:
                type: string
                description: GSE accession number
              score:
                type: number
                format: float
                description: Relevance score (cosine similarity)
        examples:
          application/json:
            - dataset_id: "GSE137444"
              score: 0.8123
            - dataset_id: "GSE127884"
              score: 0.7031
      400:
        description: Bad request - missing or invalid inputs
        schema:
          type: object
          properties:
            error:
              type: string
        examples:
          application/json:
            error: "gse_ids must be a non-empty list"
      503:
        description: Service Unavailable - sentence-transformer server is not available
        schema:
          type: object
          properties:
            error:
              type: string
        examples:
          application/json:
            error: "Sentence-transformer server is not available at http://localhost:8080. Please ensure the embeddings service is running."
      500:
        description: Internal server error
        schema:
          type: object
          properties:
            error:
              type: string
    """
    logger.info(f'/relevant-datasets {log_request(request)}')
    payload = request.get_json(silent=True) or {}
    gse_ids = payload.get('gse_ids')
    query = payload.get('query')

    if not isinstance(gse_ids, list) or not gse_ids:
        return jsonify({"error": "gse_ids must be a non-empty list"}), 400
    if not isinstance(query, str) or not query.strip():
        return jsonify({"error": "query must be a non-empty string"}), 400

    gse_accessions = [str(gid).strip().upper() for gid in gse_ids if str(gid).strip()]
    gse_accessions = list(filter(lambda gid: gid.startswith('GSE'), gse_accessions))
    if not gse_accessions:
        return jsonify({"error": "At least one valid GSE ID is required"}), 400

    try:
        with requests.Session() as http_session:
            gses = _get_gse_details(gse_accessions, http_session)
        return jsonify(semantic_search.rank_by_relevance(gses, query))
    except EmbeddingsServiceError as e:
        logger.error(f'/relevant-datasets embeddings service error: {e}')
        return jsonify({"error": str(e)}), 503
    except Exception as e:
        logger.exception(f'/relevant-datasets exception {e}')
        return jsonify({"error": str(e)}), 500


@app.route('/relevant-datasets-by-embedding', methods=['POST'])
def get_relevant_datasets_by_embedding():
    """
    POST endpoint to rank GSE datasets by similarity to a user-provided embedding.
    ---
    summary: Rank GSE datasets by similarity to a provided embedding
    description: |
      Retrieves Gene Expression Omnibus Series (GSE) datasets for the provided GSE accession numbers,
      then ranks them by cosine similarity between the user-supplied embedding and dataset text
      (title, summary, overall design).
    parameters:
      - name: body
        in: body
        required: true
        schema:
          type: object
          properties:
            gse_accessions:
              type: array
              items:
                type: string
              example:
                - "GSE116672"
                - "GSE127884"
            embedding:
              type: array
              items:
                type: number
                format: float
              example: [0.12, -0.34, 0.56]
          required:
            - gse_accessions
            - embedding
    responses:
      200:
        description: Successful response with list of dataset IDs and similarity scores
        schema:
          type: array
          items:
            type: object
            properties:
              gse_accession:
                type: string
                description: GSE accession number
              score:
                type: number
                format: float
                description: Similarity score (cosine similarity)
        examples:
          application/json:
            - gse_accession: "GSE127884"
              score: 0.91
            - gse_accession: "GSE116672"
              score: 0.72
      400:
        description: Bad request - missing or invalid inputs
        schema:
          type: object
          properties:
            error:
              type: string
        examples:
          application/json:
            error: "gse_accessions must be a non-empty list"
      503:
        description: Service Unavailable - sentence-transformer server is not available
        schema:
          type: object
          properties:
            error:
              type: string
      500:
        description: Internal server error
        schema:
          type: object
          properties:
            error:
              type: string
    """
    logger.info(f'/relevant-datasets-by-embedding {log_request(request)}')
    payload = request.get_json(silent=True) or {}
    gse_accessions = payload.get('gse_accessions')
    embedding = payload.get('embedding')

    if not isinstance(gse_accessions, list) or not gse_accessions:
        return jsonify({"error": "gse_accessions must be a non-empty list"}), 400
    gse_accessions = [str(acc).strip() for acc in gse_accessions if str(acc).strip()]
    gse_accessions = list(filter(lambda gid: gid.startswith('GSE'), gse_accessions))
    if not gse_accessions:
        return jsonify({"error": "At least one valid GSE accession is required"}), 400

    if not isinstance(embedding, list) or not embedding:
        return jsonify({"error": "embedding must be a non-empty list of numbers"}), 400
    if not all(isinstance(v, (int, float)) for v in embedding):
        return jsonify({"error": "embedding must contain only numbers"}), 400

    try:
        with requests.Session() as http_session:
            gses = _get_gse_details(gse_accessions, http_session)
        return jsonify(semantic_search.rank_by_similarity(gses, np.array(embedding, dtype=float)))
    except EmbeddingsServiceError as e:
        logger.error(f'/relevant-datasets-by-embedding embeddings service error: {e}')
        return jsonify({"error": str(e)}), 503
    except Exception as e:
        logger.exception(f'/relevant-datasets-by-embedding exception {e}')
        return jsonify({"error": str(e)}), 500


@app.route('/search-datasets', methods=['GET'])
def search_datasets():
    """
    GET endpoint to search for GEO datasets via ESearch.
    ---
    summary: Search for GEO datasets
    description: Retrieves a paginated list of GSE accession numbers based on a search query.
    parameters:
      - name: query
        in: query
        type: string
        required: true
        description: The search query
      - name: page
        in: query
        type: integer
        required: false
        default: 1
        description: The page number (starting from 1)
      - name: page_size
        in: query
        type: integer
        required: false
        default: 20
        maximum: 1000
        description: The number of items per page
      - name: from_pub_date
        in: query
        type: string
        format: date
        required: false
        description: Filter datasets published after this date (YYYY-MM-DD)
      - name: to_pub_date
        in: query
        type: string
        format: date
        required: false
        description: Filter datasets published before this date (YYYY-MM-DD)
      - name: from_update_date
        in: query
        type: string
        format: date
        required: false
        description: Filter datasets updated after this date (YYYY-MM-DD)
      - name: to_update_date
        in: query
        type: string
        format: date
        required: false
        description: Filter datasets updated before this date (YYYY-MM-DD)
      - name: experiment_types
        in: query
        type: array
        items:
          type: string
        collectionFormat: multi
        required: false
        description: Filter by experiment types
    responses:
      200:
        description: Successful response with total count and a list of GSE accessions
        schema:
          $ref: '#/definitions/PaginatedDatasets'
      400:
        description: Bad request - missing or invalid parameters
        schema:
          type: object
          properties:
            error:
              type: string
    """
    logger.info(f'/search-datasets {log_request(request)}')
    query = request.args.get('query')
    if not query:
        return jsonify({"error": "query parameter is required"}), 400

    try:
        page = request.args.get('page', default=1, type=int)
        page_size = request.args.get('page_size', default=20, type=int)

        if page < 1:
            return jsonify({"error": "page parameter must be at least 1"}), 400
        if page_size < 1:
            return jsonify({"error": "page_size parameter must be at least 1"}), 400

        from_pub_date_str = request.args.get('from_pub_date')
        to_pub_date_str = request.args.get('to_pub_date')
        from_update_date_str = request.args.get('from_update_date')
        to_update_date_str = request.args.get('to_update_date')
        experiment_types = request.args.getlist('experiment_types')

        def parse_date(date_str):
            if not date_str:
                return None
            try:
                return datetime.datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                raise ValueError(f"Invalid date format for '{date_str}', expected YYYY-MM-DD")

        filter_args = {}
        if from_pub_date_str:
            filter_args['from_pub_date'] = parse_date(from_pub_date_str)
        if to_pub_date_str:
            filter_args['to_pub_date'] = parse_date(to_pub_date_str)
        if from_update_date_str:
            filter_args['from_update_date'] = parse_date(from_update_date_str)
        if to_update_date_str:
            filter_args['to_update_date'] = parse_date(to_update_date_str)
        if experiment_types:
            filter_args['experiment_types'] = experiment_types

        filters = DatasetSearchFilters(**filter_args)
        page_size = min(page_size, 1000)

        with requests.Session() as http_session:
            searcher = DatasetsSearch(http_session)
            result = searcher.search(query, filters=filters, page=page, page_size=page_size)
            return jsonify(asdict(result))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.exception(f'/search-datasets exception {e}')
        return jsonify({"error": str(e)}), 500


if __name__ == '__main__':
    app.run(host='0.0.0.0', debug=True)
